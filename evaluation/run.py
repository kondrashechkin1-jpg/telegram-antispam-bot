"""Run as python -m evaluation.run. Paid mode requires EVAL_CONFIRM=LUNA-100."""
import argparse
import asyncio
import hashlib
import json
import logging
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
    records = await conn.fetch("""SELECT b.update_id, b.model,
        COALESCE(b.estimated_micro, b.reserved_micro) AS cost, r.result
        FROM public.ai_request_budget b LEFT JOIN public.luna_stage2_results r USING(update_id)
        WHERE b.update_id BETWEEN -100 AND -1""")
    spent = 0
    for record in records:
        if record["model"] != MODEL or record["cost"] is None or record["cost"] < 0:
            raise SystemExit("Некорректная запись бюджета оценки.")
        spent += record["cost"]
        row = rows[-record["update_id"]-1]
        if record["result"] is None:
            # A crash after reservation must never cause an automatic second POST.
            row["status"] = "reserved_no_result"
        else:
            row.update(json.loads(record["result"]))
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


async def evaluate(conn, rows, prices, key, mode, spent):
    remaining = await conn.fetchval("""SELECT 100-count(*) FROM public.ai_request_budget
        WHERE day=to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD')""")
    print(f"EVAL_CHECK model={MODEL} prices={prices} daily_left={remaining} accounted_micro={spent}")
    if all(r["status"] != "not_run" for r in rows):
        return "all_reserved"
    if remaining <= 0:
        return "daily_limit"
    app = NS(bot_data={"db": LockedSession(conn)})
    if not await ai_support.available(app, MODEL, key):
        raise SystemExit("GET /v1/models/gpt-6-luna не подтвердил доступ.")
    if mode == "check":
        print("EVAL_READY")
        return "check_only"
    for r in sorted(rows, key=lambda r: (r["id"]-1) % 20):
        if r["status"] != "not_run":
            continue
        if spent + reserve(r, prices) > LIMIT:
            return "stage_budget"
        await score(r, app, prices)
        if r["status"] == "not_run":
            return "budget_or_access"
        await conn.execute("""INSERT INTO public.luna_stage2_results(update_id,result)
            VALUES ($1,$2::jsonb)""", -r["id"], json.dumps(r, ensure_ascii=False))
        print("EVAL_SAVED", r["id"], r["status"], r["luna"], flush=True)
        if not r["luna"] or r["cost_usd"] is None:
            return "api_or_usage_error"
        spent += ai_support.cost_micro(prices, r["input_tokens"], r["output_tokens"])
    return "finished"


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
            reason = "interrupted"
            try:
                reason = await evaluate(conn, rows, prices, key, args.mode, spent)
            finally:
                if args.mode == "run":
                    emit(rows, args.out, reason)
            if reason == "api_or_usage_error":
                raise SystemExit("Остановка после ошибки API или отсутствия usage.")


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
