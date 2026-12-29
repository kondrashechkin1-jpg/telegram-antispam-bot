"""Unresolved moderation events must be investigable without chat content."""
import json
from telegram.error import TimedOut


async def test_review_keeps_identifiers_but_not_message_contents(case):
    case.msg.text = "Быстрые деньги секретное сообщение"
    case.msg.delete.side_effect = TimedOut("private-provider-message")
    await case.process()
    case.pool.query("UPDATE moderation_jobs SET due=0")
    await case.process()
    row = case.pool.query("SELECT stage,payload FROM moderation_jobs WHERE update_id=?", 7).fetchone()
    data = json.loads(row["payload"])
    assert row["stage"] == "review"
    assert data["previous_stage"] == "deleting"
    assert data["user"] == 42
    assert data["message"] == 5
    assert data["planned"] == "delete_and_warn_regular_first"
    assert data["source"] == "heuristic"
    assert "body" not in data
    assert "context" not in data
    assert "record" not in data
    assert "reason" not in data
    assert "секретное" not in row["payload"]
    assert "private-provider-message" not in row["payload"]


async def test_unknown_ban_review_keeps_history_id(case):
    import bot
    await bot.save_join(-100, 42, case.now, case.pool)
    await case.process()
    case.update.update_id += 1
    case.msg.message_id += 1
    case.tg.ban_chat_member.side_effect = TimedOut("remote secret")
    await case.process()
    row = case.pool.query("SELECT stage,payload FROM moderation_jobs WHERE update_id=?", 8).fetchone()
    assert row["stage"] == "review"
    data = json.loads(row["payload"])
    assert data["previous_stage"] == "sanctioning"
    assert data["history_id"] > 0
    assert data["user"] == 42
    assert data["message"] == 6
    assert data["planned"] == "delete_and_ban"
    assert "Быстрые деньги" not in row["payload"]
    assert "remote secret" not in row["payload"]


async def test_successful_job_discards_entire_payload(case):
    await case.process()
    row = case.pool.query("SELECT stage,payload FROM moderation_jobs WHERE update_id=?", 7).fetchone()
    assert row["stage"] == "done"
    assert json.loads(row["payload"]) == {}
