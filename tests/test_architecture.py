import ast
import asyncio
from graphlib import TopologicalSorter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

import bot
from database import history, migrations
from handlers.messages import check_message


async def run(case):
    return await check_message(bot._runtime(), case.update, case.ctx)


async def test_active_decision(luna):
    decision = await run(luna)
    assert (decision.source, decision.reason, decision.confidence) == ("ai", "ai: тест", 0.95)
    assert decision.planned == decision.executed == "delete_and_warn_regular_first"
    assert decision.notice_sent and decision.error is None
    assert await run(luna) is None
    assert luna.post.await_count == 1


@pytest.mark.parametrize("failure", ["delete", "notice", "mute", "ban"])
async def test_partial_outcome(case, failure):
    if failure == "ban":
        await bot.save_join(-100, 42, case.now, case.pool)
    for _ in range({"ban": 1, "mute": 2}.get(failure, 0)):
        await case.process()
        case.update.update_id += 1
    methods = {"delete": case.msg.delete, "notice": case.tg.send_message,
               "mute": case.tg.restrict_chat_member, "ban": case.tg.ban_chat_member}
    methods[failure].side_effect = TimeoutError("private detail")
    result = await run(case)
    assert result.error == "TimeoutError"
    assert not result.notice_sent
    assert result.executed == ("none" if failure == "delete" else "delete")
    assert result.planned == {"ban": "delete_and_ban", "mute": "delete_and_mute"}.get(
        failure, "delete_and_warn_regular_first")


async def test_db_unavailable_before_claim(case, monkeypatch):
    monkeypatch.setattr(case.pool, "acquire", Mock(side_effect=ConnectionError))
    assert await run(case) is None
    case.msg.delete.assert_not_awaited()
    assert case.member() is None


async def test_db_history_failure_rolls_back_counts_after_delete(case, monkeypatch):
    monkeypatch.setattr(history, "record", AsyncMock(side_effect=ConnectionError))
    result = await run(case)
    assert (result.executed, result.error) == ("delete", "ConnectionError")
    assert case.member()["total_violations"] == 0
    assert not case.history()
    assert await run(case) is None
    case.msg.delete.assert_awaited_once()
    case.tg.send_message.assert_not_awaited()


@pytest.mark.parametrize("failure", ["connect", "migration", None])
async def test_start_and_shutdown(monkeypatch, failure):
    pool = MagicMock()
    pool.close = AsyncMock()
    connect = AsyncMock(return_value=pool, side_effect=ConnectionError if failure == "connect" else None)
    monkeypatch.setattr(bot.asyncpg, "create_pool", connect)
    monkeypatch.setattr(bot, "migrate_schema",
                        AsyncMock(side_effect=RuntimeError if failure == "migration" else None))
    app = SimpleNamespace(bot_data={}, bot=SimpleNamespace(id=1, username="offline"))
    if failure:
        with pytest.raises(ConnectionError if failure == "connect" else RuntimeError):
            await bot.init_db(app)
        assert "diag_heartbeat" not in app.bot_data
        assert pool.close.await_count == int(failure == "migration")
        return
    await bot.init_db(app)
    tasks = [app.bot_data[k] for k in ("diag_heartbeat", "history_cleanup")]
    await asyncio.sleep(0)
    await bot.close_db(app)
    assert all(t.cancelled() for t in tasks)
    pool.close.assert_awaited_once()


def test_versions_strictly_increasing():
    versions = [n for n, _ in migrations.MIGRATIONS]
    assert versions == sorted(set(versions)) and versions[0] == 1


async def test_token_redaction(monkeypatch, caplog):
    monkeypatch.setattr(bot, "BOT_TOKEN", "offline-marker")
    await bot.diagnostic_error(None, SimpleNamespace(error=ValueError(bot.BOT_TOKEN)))
    assert "<redacted>" in caplog.text and bot.BOT_TOKEN not in caplog.text
    assert bot.BOT_TOKEN not in repr(bot._runtime())


def test_import_graph():
    root = Path(__file__).resolve().parents[1]
    paths = [root / "bot.py", root / "ai_support.py"]
    for folder in ("ai", "config", "database", "handlers", "moderation", "services", "evaluation"):
        paths.extend((root / folder).glob("*.py"))
    graph = TopologicalSorter()
    for path in paths:
        name = ".".join(path.relative_to(root).with_suffix("").parts)
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.ImportFrom):
                prefix = name.rpartition(".")[0] + "." if node.level else ""
                module = (prefix + (node.module or "")).rstrip(".")
                graph.add(name, module, *(module + "." + item.name for item in node.names))
            elif isinstance(node, ast.Import):
                graph.add(name, *(item.name for item in node.names))
    assert list(graph.static_order())
