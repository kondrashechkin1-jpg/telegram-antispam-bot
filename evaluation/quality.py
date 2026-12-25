import csv
import json
import math
import os
import time
from pathlib import Path
from statistics import mean
from types import SimpleNamespace as NS
from unittest.mock import patch

from config import constants

with patch.dict(os.environ, dict(BOT_TOKEN="", DATABASE_URL="", ALLOWED_CHAT_ID="0",
                                 OPENAI_MODEL=constants.LUNA_MODEL, OPENAI_API_KEY="")):
    import bot

DATA = Path(__file__).with_name("messages.jsonl")
CATS = dict(ordinary="Обычные", explicit="Явный спам", hidden="Скрытая реклама",
            quote="Цитаты", ambiguous="Неоднозначные")
LABELS = ("message_spam", "quoted_spam", "intentional_promotion")


def message(r):
    return NS(text=r["message"], entities=[], caption_entities=[],
              quote=NS(text=r["visible_quote"]) if r["visible_quote"] else None)


def action(labels, quote):
    if labels["intentional_promotion"] and (labels["message_spam"] or quote):
        return "violation"
    if quote and labels["quoted_spam"]:
        return "delete_only"
    return "allow"


def baseline():
    rows = []
    for line in DATA.read_text(encoding="utf8").splitlines():
        r = json.loads(line)
        labels = r.pop("expected")
        msg = message(r)
        start = time.perf_counter_ns()
        score, obvious, old, reasons = bot.assess(msg, msg.text, {"joined_at": None, "message_count": 2})
        flagged = old or score >= constants.SPAM_SCORE_THRESHOLD or obvious
        elapsed = (time.perf_counter_ns() - start) / 1e6
        r.update(expected=action(labels, msg.quote), heuristic="violation" if flagged else "allow",
                 score=score, reasons=reasons, heuristic_ms=elapsed, status="not_run", luna="",
                 luna_ms=None, input_tokens=None, output_tokens=None, cached_tokens=None,
                 cost_usd=None, confidence=None, attempts=0, retry_after_s=0,
                 cooldown_until=0, rate_limited=None)
        for key in LABELS:
            r["expected_" + key] = labels[key]
            r["luna_" + key] = None
        rows.append(r)
    if [r["id"] for r in rows] != list(range(1, 101)):
        raise ValueError("Expected 100 consecutive unique IDs")
    return rows


def outcome(r, system):
    if not r[system]:
        return ""
    actual = r[system] == "violation"
    return ("T" if actual == (r["expected"] == "violation") else "F") + ("P" if actual else "N")


def pct(n, d):
    return f"{100*n/d:.2f}%" if d else "—"


def metrics(rows, system):
    counts = [sum(outcome(r, system) == key for r in rows) for key in ("TP", "TN", "FP", "FN")]
    tp, tn, fp, fn = counts
    n = sum(counts)
    times = sorted(r[system+"_ms"] for r in rows if r[system] and r[system+"_ms"] is not None)
    return [n, *counts, pct(tp+tn, n), pct(tp, tp+fp), pct(tp, tp+fn), pct(2*tp, 2*tp+fp+fn),
            f"{mean(times):.4f}" if times else "—",
            f"{times[math.ceil(.95*len(times))-1]:.4f}" if times else "—"]


def report(rows, folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "results.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, lineterminator="\n", fieldnames=[*rows[0], "heuristic_result", "luna_result"])
        writer.writeheader()
        for r in rows:
            writer.writerow(dict(r, heuristic_result=outcome(r, "heuristic"), luna_result=outcome(r, "luna")))
    paired = [r for r in rows if r["luna"]]
    attempted = [r for r in rows if r["status"] != "not_run"]
    attempts = sum(max(1, r["attempts"]) for r in attempted)
    lines = ["# Оценка антиспама на 100 синтетических сообщениях", "",
             f"Валидные ответы Luna — {len(paired)} из 100. Попытки — {attempts}. "
             f"Без вердикта после попытки — {attempts-len(paired)}.",
             "Положительный класс — нарушение автора. Удаление цитаты без санкции не считается нарушением.",
             "Контекст — обычный участник, не первое сообщение. Эвристика видит текст автора.",
             "Прочерк означает неопределённую метрику. p95 по верхнему рангу. "
             "Время эвристики — локальный расчёт, Luna — HTTP до ответа без проверки модели и БД.",
             "", "|Метод|Группа|N|TP|TN|FP|FN|Accuracy|Precision|Recall|F1|Среднее мс|p95 мс|",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    systems = [("Эвристика", "heuristic", rows)]
    if paired:
        systems.extend([("Эвристика на парах", "heuristic", paired), ("Luna", "luna", paired)])
    for name, system, source in systems:
        for cat, title in [(None, "Все"), *CATS.items()]:
            subset = [r for r in source if not cat or r["category"] == cat]
            lines.append("|" + "|".join(map(str, [name, title, *metrics(subset, system)])) + "|")
    lines += ["", "## Токены и стоимость", ""]
    known = [r for r in attempted if r["cost_usd"] is not None]
    if known:
        lines.append(f"С учётом usage для {len(known)} из {attempts} попыток. "
                     f"Вход {sum(r['input_tokens'] for r in known)}, выход {sum(r['output_tokens'] for r in known)}. "
                     f"Расчёт по заданным ставкам {sum(r['cost_usd'] for r in known):.8f} USD.")
    if len(known) < attempts:
        lines.append("Нет полного usage. Итоговая стоимость неизвестна.")
    if not attempted:
        lines.append("Запросов к Luna не было. Потрачено $0 и 0 токенов. Сравнение пока недоступно.")
    lines += ["", "## Разбор расхождений", ""]
    for cat, title in CATS.items():
        lines += ["### " + title, ""]
        for name, system, source in systems:
            if name == "Эвристика на парах":
                continue
            group = [r for r in source if r["category"] == cat]
            if not group:
                continue
            wrong = [r for r in group if r[system] != r["expected"]]
            lines.append(f"**{name}**. Расхождений по действию — {len(wrong)} из {len(group)}.")
            if system == "luna":
                for key in LABELS:
                    ids = [str(r["id"]) for r in group if r["expected_"+key] != r["luna_"+key]]
                    lines.append(f"- Расхождения {key} — {', '.join(ids) or 'нет'}")
            for r in wrong:
                quote = f" [цитата «{r['visible_quote']}»]" if r["visible_quote"] else ""
                detail = f", баллы {r['score']}" if system == "heuristic" else ""
                lines.append(f"- №{r['id']} «{r['message']}»{quote} — {r['expected']} → "
                             f"{r[system]} ({outcome(r,system)}{detail})")
            lines.append("")
    lines += ["## Что проверить до изменения правил", "",
              "На исходном наборе 60 нарушений автора и 40 примеров без нарушения. "
              "Пять из последних требуют удаления цитаты без санкций. "
              "Точное совпадение по трём действиям у эвристики — 41 из 100.",
              "", "- **Цитаты.** №61–65 — жалобы и предупреждения. Автор не наказан верно, "
              "но все пять цитат остались бы в чате. В №66–70 пропущено продвижение чужого предложения. "
              "Эвристика не видит цитату. Проверять удаление и санкцию отдельно.",
              "- **Скрытая реклама.** Найден только №42. В №41, 43–45 ноль баллов, хотя автор "
              "продаёт услугу или ведёт в профиль. Проверить сочетание предложения с направлением "
              "в личный канал. Простое снижение порога не поможет при нуле баллов.",
              "- **Неоднозначные.** Все пять ложных срабатываний здесь. В №81, 82, 87 обсуждают "
              "признаки мошенничества, в №84 — правила, в №89 — отмену услуги. В №92 пропущено "
              "признание в партнёрской комиссии. Перед изменениями проверить разметку независимым "
              "модератором и добавить парные примеры с одинаковой лексикой и разным намерением.",
              "- Выборка синтетическая. В категориях явной и скрытой рекламы нет отрицательных "
              "примеров. Precision 100% в этих группах не доказывает безопасность фильтра."]
    (folder / "report.md").write_text("\n".join(lines)+"\n", encoding="utf8")
