"""Standalone release check. Starts an isolated socket-only database, never uses a supplied DSN."""
import ast
import json
import asyncio
import os
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import asyncpg
from telegram.constants import ChatMemberStatus

# Do not import deployment credentials or inherit PostgreSQL connection settings.
for key in list(os.environ):
    if key.startswith(("PG", "OPENAI_", "TEST_", "AI_")):
        del os.environ[key]
os.environ.update(BOT_TOKEN="", DATABASE_URL="", ALLOWED_CHAT_ID="-100", DRY_RUN="false")
import bot

BASE = "6ee4edbbd7168d8646059a008a00af17bf08fa08"


async def main_schema(conn):
    # Extract only the constant SQL calls in main's init_db, excluding the DRY_RUN branch.
    tree = ast.parse(subprocess.check_output(["git", "show", BASE + ":bot.py"]))
    init = next(n for n in tree.body if getattr(n, "name", None) == "init_db")
    block = next(n for n in init.body if isinstance(n, ast.AsyncWith))
    for stmt in block.body:
        if isinstance(stmt, ast.If):
            assert stmt.test.id == "DRY_RUN"
            continue
        call = stmt.value.value
        assert call.func.attr == "execute" and len(call.args) == 1
        await conn.execute(ast.literal_eval(call.args[0]))


async def crash_child(path, uid):
    # The parent owns this socket-only server. Telegram is always mocked.
    from database.jobs import Job
    pool = await asyncpg.create_pool(host=path, port=5432, user="postgres", database="postgres",
                                    min_size=1, max_size=3)
    api = AsyncMock()
    ctx = NS(application=NS(bot_data={"db": pool, "admin_ids": set()}, bot=api), bot=api)
    msg = NS(text="Быстрые деньги", entities=[], caption_entities=[], message_id=uid, delete=AsyncMock())
    update = NS(update_id=uid, effective_message=msg, effective_chat=NS(id=-100),
                effective_user=NS(id=77, is_bot=False, full_name="Test"))
    original = Job.save

    async def checkpoint(self, stage, *args, **kwargs):
        await original(self, stage, *args, **kwargs)
        if uid == 301 and stage == "deleted":
            msg.delete.assert_awaited_once()
            os._exit(31)  # No cleanup, deletion checkpoint committed.

    async def accepted(*args, **kwargs):
        os._exit(32)  # Telegram may have accepted the ban. No response.

    Job.save = checkpoint
    api.ban_chat_member.side_effect = accepted
    await bot.check_message(update, ctx)
    raise AssertionError("crash point not reached")


async def verify_restart(path, pool):
    from handlers.messages import recover
    api = AsyncMock()
    app = NS(bot_data={"db": pool, "admin_ids": set()}, bot=api)
    await bot.save_join(-100, 77, bot.datetime.now(bot.timezone.utc), pool)
    for uid, expected, pending, final in [(301, 31, "deleted", "done"),
                                           (302, 32, "sanctioning", "review")]:
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import asyncio,sys; from check_postgres import crash_child; "
            "asyncio.run(crash_child(sys.argv[1],int(sys.argv[2])))", path, str(uid),
            cwd=Path(__file__).parent, env={"PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        assert await asyncio.wait_for(child.wait(), 30) == expected
        sql = "SELECT stage FROM moderation_jobs WHERE update_id=$1"
        assert await pool.fetchval(sql, uid) == pending
        async with pool.acquire() as conn:
            await bot.migrate_schema(conn)
        await pool.execute("UPDATE moderation_jobs SET due=0,created=created-30 WHERE update_id=$1", uid)
        await asyncio.gather(recover(bot._runtime(), app), recover(bot._runtime(), app))
        assert await pool.fetchval(sql, uid) == final
        payload = json.loads(await pool.fetchval(
            "SELECT payload FROM moderation_jobs WHERE update_id=$1", uid))
        if final == "done":
            assert payload == {}
        else:
            assert payload["previous_stage"] == "sanctioning"
            assert payload["message"] == uid and payload["user"] == 77
            assert payload["history_id"] > 0
            assert payload["planned"] == "delete_and_ban"
            assert "Быстрые деньги" not in json.dumps(payload, ensure_ascii=False)
    assert await pool.fetchval("SELECT count(*) FROM moderation_history WHERE user_id=77") == 2
    assert await pool.fetchval("SELECT execution_status FROM moderation_history WHERE message_id=302") == "unknown"
    assert tuple(await pool.fetchrow("SELECT message_count,total_violations FROM group_members WHERE user_id=77")) == (2, 2)
    api.delete_message.assert_not_awaited()
    api.ban_chat_member.assert_not_awaited()
    api.send_message.assert_not_awaited()
    print("PASS process exit after deletion and during ban, restart with two workers")


async def verify_sql_failure(pool):
    from dataclasses import replace
    from unittest.mock import patch
    import httpx
    from handlers.messages import check_message, recover

    # A real constraint failure after UPDATE must roll back the counters, while
    # preserving the previous committed deletion checkpoint and AI reservation.
    await pool.execute("""ALTER TABLE moderation_history ADD CONSTRAINT test_failure
                       CHECK (message_id <> 401)""")
    await bot.save_join(-100, 78, bot.datetime.now(bot.timezone.utc), pool)
    api = AsyncMock()
    app = NS(bot_data={"db": pool, "admin_ids": set()}, bot=api)
    ctx = NS(application=app, bot=api)
    msg = NS(text="Мой VPN в био", entities=[], caption_entities=[], message_id=401, delete=AsyncMock())
    update = NS(update_id=401, effective_chat=NS(id=-100), effective_message=msg,
                effective_user=NS(id=78, is_bot=False, full_name="Test"))
    cfg = replace(bot._runtime(), AI_MODEL="gpt-6-luna", AI_MODERATION_ENABLED=True,
                  OPENAI_API_KEY="offline")
    http = AsyncMock()
    http.__aenter__.return_value = http
    http.get.return_value = httpx.Response(200, request=httpx.Request("GET","https://example.invalid"),
                                         json={"id": cfg.AI_MODEL})
    http.post.return_value = httpx.Response(429, request=httpx.Request("POST","https://example.invalid"))
    with patch.dict(os.environ, OPENAI_LUNA_INPUT_USD_PER_MILLION="1",
                    OPENAI_LUNA_OUTPUT_USD_PER_MILLION="1"), patch("httpx.AsyncClient", return_value=http):
        await check_message(cfg, update, ctx)
        assert await pool.fetchval("SELECT stage FROM moderation_jobs WHERE update_id=401") == "deleted"
        assert await pool.fetchval("SELECT total_violations FROM group_members WHERE user_id=78") == 0
        await pool.execute("""ALTER TABLE moderation_history DROP CONSTRAINT test_failure;
                            UPDATE moderation_jobs SET due=0,created=created-30 WHERE update_id=401""")
        await recover(cfg, app)
        http.post.assert_awaited_once()
    msg.delete.assert_awaited_once()
    api.delete_message.assert_not_awaited()
    assert await pool.fetchval("SELECT count(*) FROM ai_request_budget WHERE update_id=401") == 1
    assert await pool.fetchval("SELECT total_violations FROM group_members WHERE user_id=78") == 1
    assert await pool.fetchval("SELECT count(*) FROM moderation_history WHERE message_id=401") == 1
    print("PASS mocked Luna 429 + PostgreSQL constraint failure, recovery without repeating APIs")


async def verify(path):
    async with asyncpg.create_pool(host=path, port=5432, user="postgres", database="postgres",
                                   min_size=1, max_size=4) as pool:
        async with pool.acquire() as c:
            print(await c.fetchval("SHOW server_version"))
            await c.execute("CREATE SCHEMA fresh")
            await c.execute("SET search_path TO fresh")
            await bot.migrate_schema(c)
            assert await c.fetchval("SELECT count(*) FROM fresh.moderation_updates") == 0
            await c.execute("SET search_path TO public")
            await main_schema(c)
            await c.execute("""
                INSERT INTO group_members(chat_id,user_id,violations,total_violations)
                    VALUES(-100,11,2,7);
                INSERT INTO moderation_history(chat_id,user_id,reason,violation_type,decision_source,action)
                    VALUES(-100,11,'old','ad','heuristic','warn');
                INSERT INTO moderation_simulation(chat_id,user_id,violations) VALUES(-100,11,2);
                INSERT INTO ai_request_budget(update_id,month,day) VALUES(1,'2026-01','2026-01-01');
            """)
            # Inject a failure after several DDL statements and verify atomic rollback.
            await c.execute("ALTER TABLE ai_request_budget RENAME TO old_budget")
            await c.execute("CREATE VIEW ai_request_budget AS SELECT * FROM old_budget")
            try:
                await bot.migrate_schema(c)
            except asyncpg.WrongObjectTypeError:
                pass
            else:
                raise AssertionError("Migration should reject the conflicting view")
            assert await c.fetchval("SELECT to_regclass('public.moderation_updates') IS NULL")
            assert not await c.fetchval("""SELECT EXISTS(SELECT FROM information_schema.columns
                WHERE table_schema='public' AND table_name='moderation_history'
                AND column_name='execution_status')""")
            await c.execute("DROP VIEW ai_request_budget; ALTER TABLE old_budget RENAME TO ai_request_budget")
            await bot.migrate_schema(c)
            await bot.migrate_schema(c)
            assert tuple(await c.fetchrow("SELECT violations,total_violations FROM group_members")) == (2, 7)
            assert tuple(await c.fetchrow("SELECT reason,execution_status FROM moderation_history")) == ("old", None)
            assert await c.fetchval("SELECT violations FROM moderation_simulation") == 2
            assert tuple(await c.fetchrow("SELECT reserved_micro,estimated_micro,model FROM ai_request_budget")) == (5000, None, None)
            await main_schema(c)
            await c.execute("INSERT INTO ai_request_budget(month,day,update_id) VALUES('2026-01','2026-01-01',2)")
            assert await c.fetchval("SELECT sum(reserved_micro) FROM ai_request_budget") == 10000

        telegram = AsyncMock()
        telegram.get_chat_member.return_value = NS(status=ChatMemberStatus.MEMBER)
        ctx = NS(application=NS(bot_data={"db": pool}), bot=telegram)
        await bot.save_join(-100, 42, bot.datetime.now(bot.timezone.utc), pool)
        msg = NS(text="Быстрые деньги", entities=[], caption_entities=[], message_id=17, delete=AsyncMock())
        update = NS(update_id=101, effective_message=msg, effective_chat=NS(id=-100),
                    effective_user=NS(id=42, is_bot=False, full_name="Test"))
        for i in (101, 102):
            update.update_id = i
            msg.message_id = i
            await asyncio.gather(bot.check_message(update, ctx), bot.check_message(update, ctx))
        assert msg.delete.await_count == 2
        telegram.ban_chat_member.assert_awaited_once()
        assert tuple(await pool.fetchrow("""SELECT message_count,newcomer_violations,total_violations
                                            FROM group_members WHERE user_id=42""")) == (2, 2, 2)
        assert await pool.fetchval("SELECT count(*) FROM moderation_history WHERE user_id=42") == 2
        assert await pool.fetchval("SELECT execution_status FROM moderation_history WHERE message_id=102") == "success"
        from dataclasses import replace
        from ai.budget import reserve_request

        cfg = replace(bot._runtime(), AI_MAX_REQUESTS_DAY=1)
        results = await asyncio.gather(*(
            reserve_request(cfg, pool, "2026-02", "2026-02-01", uid, 5000)
            for uid in range(500, 508)))
        assert sum(bool(result) for result in results) == 1
        assert await pool.fetchval("SELECT sum(reserved_micro) FROM ai_request_budget WHERE month='2026-02'") == 5000
        async with pool.acquire() as c:
            await bot.migrate_schema(c)
        assert await pool.fetchval("SELECT count(*) FROM moderation_updates") == 2
        assert await pool.fetchval("SELECT total_violations FROM group_members WHERE user_id=42") == 2
        assert await pool.fetchval("SELECT execution_status FROM moderation_history WHERE message_id=102") == "success"
        assert await pool.fetchval("SELECT sum(reserved_micro) FROM ai_request_budget") == 15000
        await verify_restart(path, pool)
        await verify_sql_failure(pool)
        print("PASS budget contention and reapplication after moderation")
        print("PASS fresh, main upgrade, atomic rollback, repeat, old SQL, concurrent duplicate delivery")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    binaries = Path(sysconfig.get_path("purelib")) / "pgserver/pginstall/bin"
    with tempfile.TemporaryDirectory(prefix="release-pg-", dir="/tmp") as root:
        data = Path(root) / "data"
        subprocess.run([binaries / "initdb", "-D", data, "-U", "postgres", "--auth-local=trust",
                        "--auth-host=reject", "--locale=C", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL)
        ctl = [binaries / "pg_ctl", "-D", data, "-w"]
        subprocess.run([*ctl, "-l", Path(root) / "log", "-o", f"-k {root} -h '' -p 5432", "start"], check=True)
        try:
            asyncio.run(verify(root))
        finally:
            subprocess.run([*ctl, "stop"], check=True)
