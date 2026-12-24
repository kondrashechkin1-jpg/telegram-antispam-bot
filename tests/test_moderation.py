from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ChatMemberStatus as Status
from telegram.error import Forbidden, TimedOut

import bot


@pytest.mark.parametrize("body,delete", [
    ("Добрый день", False), ("Пишите в личку", False),
    ("Официальный сайт https://example.org", False),
    ("Переходите https://example.org", True),
    ("Ссылка в профиле", True), ("Заработок от 5000", True),
    ("Пассивный доход", True), ("https://t.me/example", True),
])
async def test_filter(case, body, delete):
    case.msg.text = body
    await case.process()
    assert case.member()["message_count"] == 1
    assert case.msg.delete.await_count == len(case.history()) == int(delete)


async def test_caption_hidden_link(case):
    case.msg.text = None
    case.msg.caption = "Переходите сюда"
    case.msg.caption_entities = [NS(type="text_link", url="https://example.org")]
    await case.process()
    assert case.history()[0]["message_text"] == case.msg.caption


@pytest.mark.parametrize("skip", ["other_chat", "bot", "admin", "owner", "empty"])
async def test_exempt(case, skip):
    if skip == "other_chat":
        case.update.effective_chat.id = -200
    elif skip == "bot":
        case.update.effective_user.is_bot = True
    elif skip == "empty":
        case.msg.text = None
    else:
        case.tg.get_chat_member.return_value.status = (
            Status.OWNER if skip == "owner" else Status.ADMINISTRATOR)
    await case.process()
    case.msg.delete.assert_not_awaited()
    assert case.member() is None


@pytest.mark.parametrize("hours,new", [(None, False), (-1, False), (0, True),
                                       (23.99, True), (24, False), (25, False)])
def test_age(case, hours, new):
    date = case.now - timedelta(hours=hours) if hours is not None else None
    assert bot.effective_newcomer({"joined_at": date}, -100, 42) is new


@pytest.mark.parametrize("days,count", [(None, 0), (13.99, 2), (14, 0), (15, 0)])
def test_reset(case, days, count):
    last = case.now - timedelta(days=days) if days is not None else None
    assert bot.active_regular_violations({"last_violation_at": last, "violations": 2},
                                         case.now) == count


async def repeat(case, count):
    for _ in range(count):
        case.update.update_id += 1
        case.msg.message_id += 1
        await case.process()


async def test_regular_ladder(case):
    await repeat(case, 4)
    assert [r["action"] for r in case.history()] == [
        "delete_and_warn_regular_first", "delete_and_warn_regular",
        "delete_and_mute", "delete_and_mute"]
    assert case.member()["total_violations"] == 4
    assert [r["execution_status"] for r in case.history()] == [None, None, "success", "success"]
    assert case.tg.restrict_chat_member.await_count == 2
    args = case.tg.restrict_chat_member.await_args.kwargs
    assert args["until_date"] == case.now + timedelta(hours=24)
    assert args["permissions"].can_send_messages is False
    assert case.tg.send_message.await_count == 4
    assert "&lt;Иван&gt;" in case.tg.send_message.await_args.args[1]
    assert len(case.tasks) == 2
    case.tg.ban_chat_member.assert_not_awaited()


async def test_newcomer_ladder(case):
    await bot.save_join(-100, 42, case.now, case.pool)
    await repeat(case, 2)
    assert [r["action"] for r in case.history()] == ["delete_only_new", "delete_and_ban"]
    assert case.member()["newcomer_violations"] == 2
    assert case.member()["violations"] == 0
    assert case.history()[-1]["execution_status"] == "success"
    case.tg.ban_chat_member.assert_awaited_once_with(-100, 42, revoke_messages=False)
    case.tg.send_message.assert_not_awaited()


@pytest.mark.parametrize("new", [True, False])
async def test_simulation(case, monkeypatch, new):
    monkeypatch.setattr(bot, "DRY_RUN", True)
    if new:
        await bot.save_join(-100, 42, case.now, case.pool)
    await repeat(case, 3)
    sim = case.pool.query("SELECT * FROM moderation_simulation").fetchone()
    assert sim["newcomer_violations" if new else "violations"] == 3
    assert case.member()["total_violations"] == 0
    assert case.member()["message_count"] == 3
    assert not case.history()
    case.msg.delete.assert_not_awaited()
    case.tg.send_message.assert_not_awaited()
    case.tg.ban_chat_member.assert_not_awaited()
    case.tg.restrict_chat_member.assert_not_awaited()


async def rejoin(case):
    await bot.save_join(-100, 42, case.now - timedelta(days=30), case.pool)
    case.update.chat_member = NS(chat=case.update.effective_chat, date=case.now,
        old_chat_member=NS(status=Status.LEFT),
        new_chat_member=NS(status=Status.MEMBER, user=case.update.effective_user))
    await bot.joined(case.update, case.ctx)
    assert case.pool.query("SELECT COUNT(*) FROM group_members").fetchone()[0] == 1


async def test_rejoin_newcomer_policy(case):
    await rejoin(case)
    await case.process()
    assert case.history()[0]["action"] == "delete_only_new"


async def test_rejoin_starts_new_membership(case):
    await rejoin(case)
    assert case.member()["joined_at"] == case.now.isoformat()


@pytest.mark.parametrize("stage", ["get_chat_member", "delete", "send_message"])
async def test_telegram_failure(case, stage, caplog):
    target = case.msg if stage == "delete" else case.tg
    method = getattr(target, stage)
    method.side_effect = TimedOut() if stage == "get_chat_member" else Forbidden("denied")
    await case.process()
    method.assert_awaited_once()
    assert any(r.exc_info for r in caplog.records)
    assert len(case.history()) == int(stage == "send_message")
    if stage == "delete":
        assert case.member()["total_violations"] == 0
    if stage == "get_chat_member":
        case.msg.delete.assert_not_awaited()


@pytest.mark.parametrize("new", [True, False])
async def test_failed_sanction_not_announced(case, new):
    if new:
        await bot.save_join(-100, 42, case.now, case.pool)
    method = case.tg.ban_chat_member if new else case.tg.restrict_chat_member
    method.side_effect = Forbidden("denied")
    await repeat(case, 2 if new else 3)
    method.assert_awaited_once()
    assert case.history()[-1]["execution_status"] == "failed"
    assert case.tg.send_message.await_count == (0 if new else 2)
    assert case.history()[-1]["action"] == ("delete_and_ban" if new else "delete_and_mute")


async def test_failed_mute_distinguished(case):
    case.tg.restrict_chat_member.side_effect = Forbidden("denied")
    await repeat(case, 3)
    row = dict(case.history()[-1])
    assert row["execution_status"] == "failed"
    case.tg.restrict_chat_member.side_effect = None
    await repeat(case, 1)
    assert [r["execution_status"] for r in case.history()][-2:] == ["failed", "success"]


async def test_admin_deletion_only(case, monkeypatch):
    monkeypatch.setattr(bot, "TEST_ADMINS", True)
    case.tg.get_chat_member.return_value.status = Status.ADMINISTRATOR
    await case.process()
    case.msg.delete.assert_awaited_once()
    case.tg.send_message.assert_not_awaited()
    assert not case.history()
    assert case.member()["violations"] == 0
    assert case.member()["total_violations"] == 0


async def test_warning_cleanup(case, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(bot.asyncio, "sleep", sleep)
    await case.process()
    await case.tasks.pop()
    sleep.assert_awaited_once_with(60)
    case.tg.delete_message.assert_awaited_once_with(-100, 101)


async def test_duplicate_and_stale_join_preserve_history(case):
    await rejoin(case)
    await case.process()
    before = dict(case.member())
    history = case.history()
    assert before["newcomer_violations"] == before["total_violations"] == 1
    assert len(history) == 1
    await bot.joined(case.update, case.ctx)
    case.msg.chat_id = -100
    case.msg.new_chat_members = [case.update.effective_user]
    case.msg.date = case.now - timedelta(days=2)
    await bot.service_join(case.update, case.ctx)
    assert dict(case.member()) == before
    case.msg.date = case.now + timedelta(days=2)
    await bot.service_join(case.update, case.ctx)
    assert dict(case.member()) == {**before, "joined_at": case.msg.date.isoformat()}
    assert case.history() == history
