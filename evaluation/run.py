"""Run as python -m evaluation.run. Paid mode requires interactive consent."""
import argparse
import asyncio
import json
import os
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import asyncpg
import httpx

import ai_support
from evaluation.quality import LABELS, action, baseline, bot, message, report

MODEL = "gpt-6-luna"
LIMIT = 1_000_000  # micro USD, cumulative over the 100 fixed negative IDs


class Meter(httpx.AsyncClient):
    async def post(self, *args, **kwargs):
        row = self.row
        row["status"] = "transport_error"
        start = time.perf_counter()
        try:
            response = await super().post(*args, **kwargs)
        finally:
            row["luna_ms"] = round((time.perf_counter()-start)*1000, 3)
        row["status"] = f"http_{response.status_code}"
        if response.is_success:
            row["status"] = "invalid_response"
            usage = response.json().get("usage") or {}
            i, o = usage.get("input_tokens"), usage.get("output_tokens")
            c = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
            if all(type(n) is int and n >= 0 for n in (i, o, c)) and c <= i:
                ip, op, cp = self.prices
                cost = (ip*(i-c) + cp*c + op*o) / LIMIT
                row.update(input_tokens=i, output_tokens=o, cached_tokens=c, cost_usd=float(cost))
        return response


def reserve(row, prices):
    msg = message(row)
    request = bot.build_ai_request(bot.build_message_context(msg, msg.text))
    return ai_support.reserve_micro(prices[:2], request)


async def score(row, app, prices):
    msg = message(row)
    def client(**kw):
        instance = Meter(**kw)
        instance.row, instance.prices = row, prices
        return instance

    result = await bot.ai_shadow_check(msg, msg.text, -row["id"], app, client_factory=client)
    if result:
        labels, context = result
        row.update(status="ok", luna=action(labels, context["visible_quote"]),
                   confidence=labels["confidence"])
        for key in LABELS:
            row["luna_"+key] = labels[key]


def config():
    key = os.getenv("OPENAI_API_KEY", "").strip().strip('"').strip("'")
    dsn = os.getenv("EVAL_TEST_DATABASE_URL", "")
    rates = ai_support.rates(MODEL)
    if not key or not rates or not dsn or os.getenv("EVAL_ENV") != "test":
        raise SystemExit("Нужны тестовая среда, API-ключ, тестовая БД и обе ставки Luna.")
    cached = Decimal(os.getenv("OPENAI_LUNA_CACHED_USD_PER_MILLION", str(rates[0])))
    if not cached.is_finite() or not 0 <= cached <= rates[0]:
        raise SystemExit("Проверьте тариф кеша.")
    return key, dsn, (*rates, cached)


async def run(args):
    rows = baseline()
    if args.mode == "offline":
        report(rows, args.out)
        return
    key, dsn, prices = config()
    if os.getenv("RAILWAY_ENVIRONMENT_NAME", "").lower() in ("production", "prod"):
        raise SystemExit("Production запрещён.")
    bot.AI_MODEL, bot.OPENAI_API_KEY, bot.AI_SHADOW_ENABLED = MODEL, key, True
    os.environ.pop("OPENAI_OWNER_CHAT_ID", None)
    app = NS(bot_data={})
    if not await ai_support.available(app, MODEL, key):
        raise SystemExit("GET /v1/models/gpt-6-luna не подтвердил доступ.")
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2) as pool:
        app.bot_data["db"] = pool
        async with pool.acquire() as conn:
            # Separate session lock serializes evaluators. The bot's normal transaction
            # still enforces its own daily, monthly and monetary limits on every POST.
            if not await conn.fetchval("SELECT pg_try_advisory_lock(81827143)"):
                raise SystemExit("Оценка уже запущена.")
            spent = await conn.fetchval("""SELECT COALESCE(SUM(COALESCE(estimated_micro,
                reserved_micro)),0) FROM ai_request_budget WHERE update_id BETWEEN -100 AND -1""")
            used = set(await conn.fetchval("""SELECT COALESCE(array_agg(-update_id), ARRAY[]::bigint[])
                FROM ai_request_budget WHERE update_id BETWEEN -100 AND -1"""))
            remaining = await conn.fetchval("""SELECT 100-count(*) FROM ai_request_budget
                WHERE day=to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD')""")
            print(f"{MODEL} доступна. USD/млн вход, выход, кеш: {prices}. "
                  f"Остаток сегодня {remaining}, использовано примеров {len(used)}, "
                  f"учтено {spent/LIMIT:.6f} USD. Следующий запрос резервирует до "
                  f"{max(reserve(r, prices) for r in rows)/LIMIT:.6f} USD.")
            if args.mode == "check" or remaining <= 0 or len(used) == 100:
                return
            args.out.mkdir(parents=True, exist_ok=True)
            checkpoint = args.out / "progress.json"
            if checkpoint.exists():
                previous = json.loads(checkpoint.read_text(encoding="utf8"))
                if previous["prices"] != list(map(str, prices)):
                    raise SystemExit("Изменились тарифы.")
                for r in rows:
                    saved = previous["rows"][r["id"]-1]
                    if any(saved[k] != r[k] for k in ("id", "message", "visible_quote", "expected")):
                        raise SystemExit("Изменилась выборка.")
                    if saved["status"] != "not_run":
                        r.update(saved)
            if used != {r["id"] for r in rows if r["status"] != "not_run"}:
                raise SystemExit("Бюджет и progress.json расходятся. Проверьте каталог результатов.")
            if input("Подтверждаете проверенные тарифы и запуск на тестовой БД до 100 запросов и $1? Введите LUNA-100: ") != "LUNA-100":
                return
            # Interleave categories so that an early stop does not exclude the last groups.
            for r in sorted(rows, key=lambda r: (r["id"]-1) % 20):
                if r["id"] in used:
                    continue
                if spent + reserve(r, prices) > LIMIT:
                    print("Недостаточно бюджета этапа.")
                    break
                await score(r, app, prices)
                if r["status"] == "not_run":
                    print("Запрос не отправлен. Проверьте лимиты и доступ.")
                    break
                tmp = checkpoint.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(prices=list(map(str, prices)), rows=rows),
                                          ensure_ascii=False), encoding="utf8")
                tmp.replace(checkpoint)
                report(rows, args.out)
                print(r["id"], r["status"])
                if not r["luna"] or r["cost_usd"] is None:
                    break
                spent += ai_support.cost_micro(prices, r["input_tokens"], r["output_tokens"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("offline", "check", "run"), default="offline", nargs="?")
    parser.add_argument("--out", type=Path, required=True)
    try:
        asyncio.run(run(parser.parse_args()))
    except Exception as exc:
        raise SystemExit(f"Остановка: {type(exc).__name__}") from None
