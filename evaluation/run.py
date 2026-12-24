"""Run as python -m evaluation.run. Paid mode requires EVAL_CONFIRM=LUNA-100."""
import argparse
import asyncio
import hashlib
import json
import logging
import math
import signal
from email.utils import parsedate_to_datetime
from contextlib import asynccontextmanager
import os
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import asyncpg
import httpx

import ai_support
from evaluation.database import TEST_ENVIRONMENT, connection_settings, verify_database
from evaluation.quality import LABELS, action, baseline, bot, message, report

MODEL = "gpt-6-luna"
LIMIT = 1_000_000  # micro USD across all attempts
MAX_ATTEMPTS = 100


def interval():
    seconds = float(os.getenv("EVAL_INTERVAL_SECONDS", "10"))
    if not math.isfinite(seconds) or seconds <= 0:
        raise SystemExit("EVAL_INTERVAL_SECONDS must be finite and positive")
    return seconds


def retry_delay(header, now):
    # The bot already pauses for 300 seconds after a 429.
    try:
        delay = float(header)
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(header).timestamp() - now
        except (TypeError, ValueError, OverflowError, AttributeError):
            delay = 0
    return max(300, math.ceil(delay)) if math.isfinite(delay) else 300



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
        if response.status_code == 429:
            row["retry_after_s"] = retry_delay(response.headers.get("Retry-After"), time.time())
            row["rate_limited"] = False
            try:
                error = response.json()["error"]
                row["rate_limited"] = error.get("code") == "rate_limit_exceeded"
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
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


async def score(row, app, prices, *, retry=False):
    msg = message(row)
    def client(**kw):
        instance = Meter(**kw)
        instance.row, instance.prices = row, prices
        return instance

    update_id = -row["id"] - (100 if retry else 0)
    result = await bot.ai_shadow_check(msg, msg.text, update_id, app, client_factory=client)
    if result:
        labels, context = result
        row.update(status="ok", luna=action(labels, context["visible_quote"]),
                   confidence=labels["confidence"])
        for key in LABELS:
            row["luna_"+key] = labels[key]


def validate_environment(mode):
    env_id = os.getenv("RAILWAY_ENVIRONMENT_ID", "")
    if (os.getenv("EVAL_ENV") != "test"
            or os.getenv("RAILWAY_ENVIRONMENT_NAME", "").lower() not in {"test", "testing", "staging"}
            or env_id != TEST_ENVIRONMENT
            or os.getenv("RAILWAY_SERVICE_NAME") != "luna-evaluation"
            or os.getenv("RAILWAY_GIT_BRANCH") != "test/reliability-stage-1"):
        raise SystemExit("Ожидается отдельный сервис luna-evaluation тестовой ветки в test/testing/staging.")
    if mode == "run" and os.getenv("EVAL_CONFIRM") != "LUNA-100":
        raise SystemExit("Запуск запрещён без EVAL_CONFIRM=LUNA-100.")
    return env_id


def config():
    key = os.getenv("OPENAI_API_KEY", "").strip().strip('"').strip("'")
    rates = ai_support.rates(MODEL)
    if not key or not rates or os.getenv("EVAL_ENV") != "test":
        raise SystemExit("Нужны тестовая среда, API-ключ, тестовая БД и обе ставки Luna.")
    cached = Decimal(os.getenv("OPENAI_LUNA_CACHED_USD_PER_MILLION", str(rates[0])))
    if not cached.is_finite() or not 0 <= cached <= rates[0]:
        raise SystemExit("Проверьте тариф кеша.")
    return key, (*rates, cached)


class LockedSession:
    """Use the same session for the evaluation lock and all bot budget writes."""
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def specification(rows, prices):
    requests = [bot.build_ai_request(bot.build_message_context(message(r), r["message"]))
                for r in rows]
    labels = [{k: v for k, v in r.items() if k.startswith("expected") or k in ("id", "category")} for r in rows]
    content = json.dumps([labels, requests], sort_keys=True)
    return json.dumps(dict(model=MODEL, rates=list(map(str, prices)),
                           fingerprint=hashlib.sha256(content.encode()).hexdigest()))


async def restore(conn, rows, env_id, prices, mode):
    guard = await conn.fetchrow("""SELECT run_spec FROM public.luna_stage2_guard
        WHERE singleton AND environment_id=$1 AND db_name=current_database()""", env_id)
    if guard is None:
        raise SystemExit("Отсутствует привязка тестовой БД к этому окружению.")
    if not await conn.fetchval("SELECT pg_try_advisory_lock(81827143)"):
        raise SystemExit("Оценка уже запущена.")
    spec = specification(rows, prices)
    saved = await conn.fetchval("SELECT run_spec FROM public.luna_stage2_guard WHERE singleton")
    if saved and json.loads(saved) != json.loads(spec):
        raise SystemExit("Изменились тарифы, запросы или разметка.")
    # Keep the original row (including legacy HTTP errors) intact. The second
    # reservation is independent, with its verdict nested in the original JSON.
    records = await conn.fetch("""SELECT b.update_id, b.model,
        COALESCE(b.estimated_micro, b.reserved_micro) AS cost,
        CASE WHEN b.update_id < -100 THEN r.result->'retry' ELSE r.result - 'retry' END AS result,
        EXTRACT(EPOCH FROM r.saved_at)::float8 AS saved_epoch
        FROM public.ai_request_budget b LEFT JOIN public.luna_stage2_results r
        ON r.update_id = CASE WHEN b.update_id < -100 THEN b.update_id+100 ELSE b.update_id END
        WHERE b.update_id BETWEEN -200 AND -1 ORDER BY b.update_id DESC""")
    spent = 0
    for record in records:
        if record["model"] != MODEL or record["cost"] is None or record["cost"] < 0:
            raise SystemExit("Некорректная запись бюджета оценки.")
        spent += record["cost"]
        retry, index = divmod(-record["update_id"]-1, 100)
        row = rows[index]
        if retry and row["status"] != "http_429":
            raise SystemExit("Несогласованные записи повторной попытки.")
        result = json.loads(record["result"]) if record["result"] else None
        if result:
            if result.get("id", index+1) != index+1:
                raise SystemExit("Неверный ID результата.")
            row.update(result)
        else:
            row["status"] = "reserved_no_result"
        row["attempts"] = 1 + retry
        if row["status"] == "http_429":
            # Old records lack the response headers. Use the original save time.
            row["cooldown_until"] = row.get("cooldown_until") or (
                record["saved_epoch"] + 300)
    if mode == "run" and not saved:
        await conn.execute("""UPDATE public.luna_stage2_guard SET run_spec=$1::jsonb
            WHERE singleton AND run_spec IS NULL""", spec)
    return spent


def emit(rows, folder, reason):
    report(rows, folder)
    print("EVAL_STOP", reason)
    for row in rows:
        print("EVAL_ROW", json.dumps(row, ensure_ascii=False))
    for line in (folder / "report.md").read_text(encoding="utf8").splitlines():
        print("EVAL_REPORT", line)


def progress(rows, spent):
    count = sum(r["attempts"] for r in rows)
    valid = sum(bool(r["luna"]) for r in rows)
    usage_cost = sum(r["cost_usd"] or 0 for r in rows)
    print(f"EVAL_PROGRESS attempts={count} left={max(0, MAX_ATTEMPTS-count)} "
          f"valid={valid} usage_estimate_usd={usage_cost:.8f} accounted_usd={spent/LIMIT:.6f} "
          f"remaining_usd={max(0, LIMIT-spent)/LIMIT:.6f}", flush=True)
    return count


def candidates(rows):
    requested = os.getenv("EVAL_RETRY_ID", "")
    if requested:
        if requested not in {str(r["id"]) for r in rows}:
            raise SystemExit("Invalid EVAL_RETRY_ID")
        r = rows[int(requested)-1]
        # A legacy 429 has no code. Its explicit ID is the operator's opt-in.
        if (r["status"] == "http_429" and r["attempts"] == 1
                and r["rate_limited"] is not False and not r["luna"]):
            yield r, True
        else:
            print("EVAL_RETRY_SKIPPED", requested, r["status"])
    for r in sorted(rows, key=lambda r: (r["id"]-1) % 20):
        if r["status"] == "not_run" and not r["attempts"]:
            yield r, False


async def save(conn, row, retry):
    payload = json.dumps(row, ensure_ascii=False)
    if retry:
        result = await conn.execute("""UPDATE public.luna_stage2_results
            SET result=jsonb_set(result,'{retry}',$2::jsonb)
            WHERE update_id=$1 AND result->>'status'='http_429'
            AND NOT (result ? 'retry')""", -row["id"], payload)
        if result != "UPDATE 1":
            raise RuntimeError("Retry not persisted")
    else:
        await conn.execute("""INSERT INTO public.luna_stage2_results(update_id,result)
            VALUES ($1,$2::jsonb)""", -row["id"], payload)


async def evaluate(conn, rows, prices, key, mode, spent, stop=None):
    stop = stop or asyncio.Event()
    delay = interval()
    count = progress(rows, spent)
    if count >= MAX_ATTEMPTS:
        return "attempt_limit"
    remaining = await conn.fetchval("""SELECT 100-count(*) FROM public.ai_request_budget
        WHERE day=to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD')""")
    print(f"EVAL_CHECK model={MODEL} prices={prices} daily_left={remaining} interval_s={delay}")
    if remaining <= 0:
        return "daily_limit"
    wait = max(r["cooldown_until"] for r in rows) - time.time()
    if wait > 0:
        print(f"EVAL_RETRY_AFTER seconds={math.ceil(wait)}")
        return "rate_limit_cooldown"
    app = NS(bot_data={"db": LockedSession(conn)})
    if not await ai_support.available(app, MODEL, key):
        return "model_unavailable"
    if mode == "check":
        print("EVAL_READY")
        return "check_only"
    for original, retry in candidates(rows):
        if count >= MAX_ATTEMPTS:
            return "attempt_limit"
        if remaining <= 0:
            return "daily_limit"
        reserved = reserve(original, prices)
        if spent + reserved > LIMIT:
            return "stage_budget"
        if count and not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
        if stop.is_set():
            return "shutdown"
        row = dict(original, status="not_run", retry_after_s=0, cooldown_until=0,
                   rate_limited=None, luna_ms=None)
        await score(row, app, prices, retry=retry)
        if row["status"] == "not_run":
            return "budget_or_access"
        row["attempts"] += 1
        if row["status"] == "http_429":
            row["cooldown_until"] = time.time() + row["retry_after_s"]
        await save(conn, row, retry)
        original.update(row)
        remaining -= 1
        spent += (reserved if row["cost_usd"] is None else
                  ai_support.cost_micro(prices, row["input_tokens"], row["output_tokens"]))
        print("EVAL_SAVED", row["id"], row["status"], row["luna"], flush=True)
        count = progress(rows, spent)
        if row["status"] == "http_429":
            print(f"EVAL_RETRY_AFTER seconds={row['retry_after_s']} until={row['cooldown_until']}")
            return "http_429"
        if not row["luna"] or row["cost_usd"] is None:
            return "api_or_usage_error"
    return "finished" if all(r["luna"] for r in rows) else "no_eligible_examples"


async def run(args):
    if args.mode == "offline":
        report(baseline(), args.out)
        return
    env_id = validate_environment(args.mode)
    settings = connection_settings()
    async with asyncpg.create_pool(**settings, min_size=1, max_size=1, command_timeout=30,
                                   server_settings={"search_path": "public"}) as pool:
        async with pool.acquire() as conn:
            await verify_database(conn, settings["database"], args.mode == "prepare")
            if args.mode == "prepare":
                print("EVAL_DB_READY")
                return
            key, prices = config()
            bot.AI_MODEL, bot.OPENAI_API_KEY, bot.AI_SHADOW_ENABLED = MODEL, key, True
            os.environ.pop("OPENAI_OWNER_CHAT_ID", None)
            logging.getLogger("bot").setLevel(logging.WARNING)
            rows = baseline()
            spent = await restore(conn, rows, env_id, prices, args.mode)
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, stop.set)
            reason = "interrupted"
            try:
                reason = await evaluate(conn, rows, prices, key, args.mode, spent, stop)
            finally:
                loop.remove_signal_handler(signal.SIGTERM)
                if args.mode == "run":
                    emit(rows, args.out, reason)
            if args.mode == "check":
                print("EVAL_STOP", reason)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("offline", "railway", "prepare", "check", "run"), default="offline", nargs="?")
    parser.add_argument("--out", type=Path, required=True)
    try:
        args = parser.parse_args()
        if args.mode == "railway":
            args.mode = os.getenv("EVAL_MODE", "prepare")
            if args.mode not in {"prepare", "check", "run"}:
                parser.error("EVAL_MODE must be prepare, check or run")
        asyncio.run(run(args))
    except Exception as exc:
        raise SystemExit(f"Остановка: {type(exc).__name__}") from None
