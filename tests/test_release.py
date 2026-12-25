"""Handler-level checks only. Telegram actions and Luna requests are mocks."""
from datetime import timedelta

import httpx
import pytest
from telegram.error import Forbidden

import bot


@pytest.mark.parametrize("new,stage", [
    (False, "warn"), (False, "mute"), (True, "ban"),
    (False, "delete_error"), (False, "mute_error"), (True, "ban_error"),
])
async def test_duplicate_delivery(case, new, stage):
    if new:
        await bot.save_join(-100, 42, case.now, case.pool)
    count = 2 if new else 3 if stage.startswith("mute") else 1
    for _ in range(count - 1):
        await case.process()
        case.update.update_id += 1
        case.msg.message_id += 1
    if stage.endswith("_error"):
        method = {"delete_error": case.msg.delete, "ban_error": case.tg.ban_chat_member,
                  "mute_error": case.tg.restrict_chat_member}[stage]
        method.side_effect = Forbidden("denied")
    await case.process()
    await case.process()
    assert case.msg.delete.await_count == count
    member = case.member()
    assert member["message_count"] == count
    violations = 0 if stage == "delete_error" else count
    assert member["total_violations"] == len(case.history()) == violations
    assert member["violations"] == (0 if new else violations)
    assert member["newcomer_violations"] == (violations if new else 0)
    assert case.tg.ban_chat_member.await_count == int(new)
    assert case.tg.restrict_chat_member.await_count == int(stage.startswith("mute"))
    assert case.tg.send_message.await_count == (0 if new else violations - int(stage == "mute_error"))
    if stage.startswith(("ban", "mute")):
        assert case.history()[-1]["execution_status"] == ("failed" if stage.endswith("_error") else "success")
    if stage.startswith("mute"):
        args = case.tg.restrict_chat_member.await_args
        assert args.args == (-100, 42)
        assert args.kwargs["until_date"] == case.now + timedelta(hours=24)
        assert args.kwargs["permissions"].can_send_messages is False
        assert case.history()[-1]["expires_at"] == args.kwargs["until_date"].isoformat()
    if stage == "warn":
        assert "первое предупреждение" in case.tg.send_message.await_args.args[1]


async def test_edit_has_own_update(case):
    case.msg.text = "Привет"
    await case.process()
    case.update.update_id += 1
    case.msg.text = "Быстрые деньги"
    await case.process()
    await case.process()
    case.msg.delete.assert_awaited_once()
    assert len(case.history()) == 1


@pytest.mark.parametrize("shadow", [True, False])
@pytest.mark.parametrize("failure", [429, 404, 500, "timeout", "daily", "monthly", "money"])
@pytest.mark.parametrize("spam", [True, False])
async def test_luna_outage(luna, monkeypatch, shadow, failure, spam):
    monkeypatch.delenv("OPENAI_OWNER_CHAT_ID")
    monkeypatch.setattr(bot, "AI_SHADOW_ENABLED", shadow)
    monkeypatch.setattr(bot, "AI_MODERATION_ENABLED", not shadow)
    luna.msg.text = "Быстрые деньги" if spam else "Хорошего дня!"
    limits = {"daily": "AI_MAX_REQUESTS_DAY", "monthly": "AI_MAX_REQUESTS_MONTH",
              "money": "AI_MONTHLY_RESERVED_USD_LIMIT"}
    if failure in limits:
        monkeypatch.setattr(bot, limits[failure], 0)
    elif failure == "timeout":
        luna.post.side_effect = httpx.ReadTimeout("offline")
    else:
        luna.post.return_value = httpx.Response(failure, request=httpx.Request("POST", "https://example.invalid"))
    await luna.process()
    if shadow:
        await luna.tasks.pop(0)
    await luna.process()
    assert luna.post.await_count == int(failure not in limits)
    assert luna.msg.delete.await_count == luna.tg.send_message.await_count == int(spam)
    assert luna.member()["total_violations"] == len(luna.history()) == int(spam)
    assert luna.member()["message_count"] == 1
    if spam:
        assert luna.history()[0]["decision_source"] == "heuristic"


@pytest.mark.parametrize("spam", [True, False])
async def test_shadow_cannot_override_rules(luna, monkeypatch, spam):
    monkeypatch.setattr(bot, "AI_MODERATION_ENABLED", False)
    monkeypatch.setattr(bot, "AI_SHADOW_ENABLED", True)
    luna.msg.text = "Быстрые деньги" if spam else "Доброе утро"
    luna.verdict(spam=not spam, intent=not spam)
    await luna.process()
    assert luna.msg.delete.await_count == int(spam)
    await luna.tasks.pop(0)
    luna.post.assert_awaited_once()
    assert luna.msg.delete.await_count == len(luna.history()) == int(spam)


async def test_member_write_failure_rolls_back_claim(case, monkeypatch):
    original = case.pool.fetchrow

    async def fail(*args):
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(case.pool, "fetchrow", fail)
    await case.process()
    case.msg.delete.assert_not_awaited()
    assert case.pool.query("SELECT count(*) FROM moderation_updates").fetchone()[0] == 0
    monkeypatch.setattr(case.pool, "fetchrow", original)
    await case.process()
    case.msg.delete.assert_awaited_once()
    assert case.member()["total_violations"] == 1


async def test_duplicate_simulation(case, monkeypatch):
    monkeypatch.setattr(bot, "DRY_RUN", True)
    await case.process()
    await case.process()
    assert case.pool.query("SELECT violations FROM moderation_simulation").fetchone()[0] == 1
    assert case.member()["message_count"] == 1
    case.msg.delete.assert_not_awaited()
    assert not case.history()
