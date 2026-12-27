"""Offline fixtures. Execute the handler's own SQL against transient SQLite."""
import json
import os
import re
import socket
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import ai_support
import httpx
import pytest
from telegram.constants import ChatMemberStatus

with patch.dict(os.environ, {
    "BOT_TOKEN": "", "DATABASE_URL": "", "ALLOWED_CHAT_ID": "-100",
    "DRY_RUN": "true", "TEST_ADMINS": "false", "TEST_FORCE_REGULAR": "false",
    "TEST_FORCE_REGULAR_USER_ID": "0", "TEST_FORCE_REGULAR_CHAT_ID": "0",
    "AI_SHADOW_ENABLED": "false", "AI_MODERATION_ENABLED": "false",
    "OPENAI_API_KEY": "", "OPENAI_MODEL": "gpt-5-nano",
}):
    import bot


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 5, 10, 12, tzinfo=timezone.utc).astimezone(tz)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in list(os.environ):
        if name.startswith("OPENAI_"):
            monkeypatch.delenv(name)
    def blocked(*args, **kwargs):
        pytest.fail("Unexpected network, polling or PostgreSQL access")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(bot.asyncpg, "create_pool", blocked)
    monkeypatch.setattr(bot.asyncpg, "connect", blocked)
    monkeypatch.setattr(bot, "ApplicationBuilder", blocked)
    monkeypatch.setattr(bot, "datetime", Clock)


class MemoryPool:
    """One connection. No PostgreSQL locking, migration or concurrency emulation."""
    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("NOW", 0, lambda: Clock.now(timezone.utc).isoformat())
        self.db.create_function("pg_advisory_xact_lock", 1, lambda key: None)
        from database.migrations import JOB_SCHEMA
        self.db.execute(JOB_SCHEMA)
        self.db.executescript("""
        CREATE TABLE moderation_updates (chat_id, update_id, PRIMARY KEY(chat_id, update_id));
        CREATE TABLE group_members (
          chat_id, user_id, joined_at, last_message_at, message_count DEFAULT 0,
          violations DEFAULT 0, newcomer_violations DEFAULT 0, last_violation_at,
          total_violations DEFAULT 0, first_violation_newcomer, PRIMARY KEY(chat_id,user_id));
        CREATE TABLE moderation_simulation (
          chat_id, user_id, violations DEFAULT 0, newcomer_violations DEFAULT 0,
          last_violation_at, PRIMARY KEY(chat_id,user_id));
        CREATE TABLE moderation_history (
          id INTEGER PRIMARY KEY, execution_status, chat_id, user_id, message_id, message_text, reason, violation_type,
          decision_source, action, occurred_at, expires_at, ai_confidence);
        CREATE TABLE ai_request_budget (month, day, update_id INTEGER PRIMARY KEY, model TEXT, reserved_micro INTEGER DEFAULT 5000, estimated_micro INTEGER);
        """)

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.db.execute("BEGIN")
        with self.db:
            yield

    def query(self, sql, *args):
        sql = re.sub(r'\$(\d+)', r'?\1', sql.replace(" FOR UPDATE", ""))
        values = [v.isoformat() if isinstance(v, datetime) else v for v in args]
        return self.db.execute(sql, values)

    async def execute(self, sql, *args):
        self.query(sql, *args)

    async def fetchval(self, sql, *args):
        row = self.query(sql, *args).fetchone()
        return row[0] if row else None

    async def fetchrow(self, sql, *args):
        row = self.query(sql, *args).fetchone()
        if row is None:
            return None
        return {k: datetime.fromisoformat(v) if k.endswith("_at") and v else v
                for k, v in dict(row).items()}


@pytest.fixture
def case(monkeypatch):
    pool = MemoryPool()
    monkeypatch.setattr(bot, "DRY_RUN", False)
    telegram = AsyncMock()
    telegram.get_chat_member.return_value = NS(status=ChatMemberStatus.MEMBER)
    telegram.send_message.return_value = NS(message_id=101)
    tasks = []
    app = NS(bot=telegram, bot_data={"db": pool}, create_task=Mock(
        side_effect=lambda coro, **kw: tasks.append(coro)))
    ctx = NS(application=app, bot=telegram)
    msg = NS(text="Быстрые деньги", caption=None, entities=[], caption_entities=[],
             message_id=5, delete=AsyncMock())
    update = NS(update_id=7, effective_message=msg, effective_chat=NS(id=-100),
                effective_user=NS(id=42, is_bot=False, full_name="<Иван>"))

    http = AsyncMock()
    http.__aenter__.return_value = http
    http.get.return_value = httpx.Response(200, request=httpx.Request("GET", "https://example.invalid"), json={"id": bot.AI_MODEL})
    monkeypatch.setattr(httpx, "AsyncClient", Mock(return_value=http))

    def verdict(spam=True, intent=True, quoted=False, confidence=0.95):
        result = dict(message_spam=spam, intentional_promotion=intent,
                      quoted_spam=quoted, confidence=confidence, reason="тест")
        http.post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://example.invalid"),
            json={"output": [{"content": [{"type": "output_text", "text": json.dumps(result)}]}]})

    async def process():
        await bot.check_message(update, ctx)

    try:
        yield NS(pool=pool, msg=msg, update=update, ctx=ctx, tg=telegram,
                 process=process, tasks=tasks, post=http.post, verdict=verdict,
                 now=Clock.now(timezone.utc),
                 history=lambda: pool.query("SELECT * FROM moderation_history").fetchall(),
                 member=lambda: pool.query("SELECT * FROM group_members").fetchone())
    finally:
        for coro in tasks:
            coro.close()
        pool.db.close()


@pytest.fixture
def ai(case, monkeypatch):
    monkeypatch.setattr(bot, "AI_MODERATION_ENABLED", True)
    monkeypatch.setattr(bot, "OPENAI_API_KEY", "offline-only")
    case.verdict()
    return case


@pytest.fixture
def luna(ai, monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(bot, "AI_MODEL", ai_support.selected_model())
    monkeypatch.setenv("OPENAI_OWNER_CHAT_ID", "12345")
    # Synthetic prices for unit tests only.
    monkeypatch.setenv("OPENAI_LUNA_INPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("OPENAI_LUNA_OUTPUT_USD_PER_MILLION", "10")
    httpx.AsyncClient.return_value.get.return_value = httpx.Response(
        200, request=httpx.Request("GET", "https://example.invalid"), json={"id": "gpt-6-luna"})
    ai.msg.text = "Сегодня вечером встреча"
    return ai
