"""Bind the Railway test bot's budget to the selected PostgreSQL service."""
import os
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

TEST_ENVIRONMENT = "71fccca7-cf71-4658-8667-a90a234b01f2"


def connection_settings():
    # All EVAL_DB_* fields come from the PostgreSQL service, independently
    # of the test bot's DSN. Never fall back to DATABASE_URL or PGHOST.
    project = os.getenv("RAILWAY_PROJECT_ID", "")
    if (os.getenv("RAILWAY_ENVIRONMENT_ID") != TEST_ENVIRONMENT
            or os.getenv("EVAL_DB_ENVIRONMENT_ID") != TEST_ENVIRONMENT
            or not project or project != os.getenv("EVAL_DB_PROJECT_ID")):
        raise SystemExit("EVAL_REFUSED: проект или окружение PostgreSQL не совпадает.")
    host = os.getenv("EVAL_DB_PRIVATE_DOMAIN", "")
    name = os.getenv("EVAL_DB_NAME", "")
    url = urlsplit(os.getenv("EVAL_TEST_DATABASE_URL", ""))
    if (not re.fullmatch(r"[a-z0-9-]+\.railway\.internal", host)
            or url.scheme not in {"postgres", "postgresql"} or url.hostname != host
            or url.port not in (None, 5432) or url.query or url.fragment
            or not name or unquote(url.path) != "/" + name
            or not url.username or not url.password):
        raise SystemExit("EVAL_REFUSED: проверьте внутренний адрес и имя тестовой БД.")
    return dict(host=host, port=5432, database=name,
                user=unquote(url.username), password=unquote(url.password))


async def verify_guard(conn, name):
    if not await conn.fetchval("""SELECT EXISTS(
        SELECT FROM public.luna_stage2_guard
        WHERE singleton AND environment_id=$1 AND db_name=$2
    )""", TEST_ENVIRONMENT, name):
        raise SystemExit("EVAL_REFUSED: существующая привязка БД не совпадает.")


async def verify_database(conn, name, prepare):
    if os.getenv("RAILWAY_ENVIRONMENT_ID") != TEST_ENVIRONMENT:
        raise SystemExit("EVAL_REFUSED: неверное окружение.")
    async with conn.transaction():
        if await conn.fetchval("SELECT current_database()") != name:
            raise SystemExit("EVAL_REFUSED: другое имя базы данных.")
        await conn.execute("SELECT pg_advisory_xact_lock(81827143)")
        # Never create a new budget: this must be the existing test bot's ledger.
        await conn.execute("""SELECT update_id, day, month, reserved_micro, estimated_micro, model
                              FROM public.ai_request_budget LIMIT 0""")
        exists = await conn.fetchval("SELECT to_regclass('public.luna_stage2_guard') IS NOT NULL")
        if exists:
            await verify_guard(conn, name)
        elif not prepare:
            raise SystemExit("EVAL_REFUSED: сначала выполните prepare.")
        if prepare:
            await conn.execute(Path(__file__).with_name("prepare_test.sql").read_text(encoding="utf8"))
            if not exists:
                await conn.execute("""INSERT INTO public.luna_stage2_guard(environment_id,db_name)
                                      VALUES ($1,$2)""", TEST_ENVIRONMENT, name)
            await verify_guard(conn, name)
        await conn.execute("SELECT update_id, result, saved_at FROM public.luna_stage2_results LIMIT 0")
