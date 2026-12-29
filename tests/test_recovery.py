import asyncio
import logging
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from telegram import Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError, TimedOut

import bot
from database import jobs, history
from services import inbox, admin_cache


def expire(case):
    case.pool.query("UPDATE moderation_jobs SET due=0, created=created-30")


def state(case):
    return case.pool.query("SELECT stage FROM moderation_jobs WHERE update_id=?",
                           case.update.update_id).fetchone()[0]


@pytest.mark.parametrize("text,spam", [
    ("Мой VPN для обхода блокировок — подключу в личке", True),
    ("Подписка на мой VPN в био", True),
    ("Цена на мой курс в профиле", True),
    ("Заработок без вложений, пишите мне в ЛС", True),
    ("Бесплатный VPN по моей ссылке https://example.org", True),
    ("Доброе утро", False),
    ("У кого работает VPN?", False),
    ("Инструкция по настройке VPN https://example.org", False),
    ("Мне прислали «быстрые деньги», это развод?", False),
    ("Жалуюсь на спам, ссылка в профиле", False),
    ("https://t.me/example", False),
])
async def test_active_fallback(ai, text, spam):
    ai.msg.text = text
    ai.post.side_effect = httpx.ReadTimeout("private")
    await ai.process()
    ai.post.assert_awaited_once()
    assert ai.msg.delete.await_count == len(ai.history()) == int(spam)


@pytest.mark.parametrize("new,confidence,allowed", [
    (True, .94, False), (True, .95, True), (False, .89, False), (False, .90, True)])
async def test_confidence_threshold_under_lock(ai, new, confidence, allowed):
    ai.msg.text = "Текст"
    if new:
        await bot.save_join(-100, 42, ai.now, ai.pool)
    for _ in range(1 if new else 2):
        await ai.process()
        ai.update.update_id += 1
    ai.verdict(confidence=confidence)
    await ai.process()
    method = ai.tg.ban_chat_member if new else ai.tg.restrict_chat_member
    assert method.await_count == int(allowed)
    assert ai.member()["total_violations"] == (1 if new else 2) + allowed


async def test_low_confidence_independent_spam(ai):
    ai.verdict(confidence=.1)
    await ai.process()
    assert ai.history()[0]["decision_source"] == "heuristic"


@pytest.mark.parametrize("stage", ["notice", "ban", "mute"])
async def test_unknown_write_never_reissued(case, stage, caplog):
    if stage == "ban":
        await bot.save_join(-100, 42, case.now, case.pool)
    for _ in range({"ban": 1, "mute": 2}.get(stage, 0)):
        await case.process()
        case.update.update_id += 1
    method = dict(delete=case.msg.delete, notice=case.tg.send_message,
                  ban=case.tg.ban_chat_member, mute=case.tg.restrict_chat_member)[stage]
    method.side_effect = TimedOut("private-marker")
    await case.process()
    expire(case)
    await case.process()
    assert state(case) == "review"
    method.assert_awaited_once()
    assert "private-marker" not in caplog.text
    if stage in ("ban", "mute"):
        assert case.history()[-1]["execution_status"] == "unknown"


@pytest.mark.parametrize("stage", ["delete", "notice", "ban"])
async def test_explicit_telegram_rate_limit(case, stage, monkeypatch):
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    if stage == "ban":
        await bot.save_join(-100, 42, case.now, case.pool)
        await case.process()
        case.update.update_id += 1
    method = dict(delete=case.msg.delete, notice=case.tg.send_message,
                  ban=case.tg.ban_chat_member)[stage]
    method.side_effect = RetryAfter(12)
    await case.process()
    await case.process()
    method.assert_awaited_once()
    assert case.pool.query("SELECT max(due) FROM moderation_jobs").fetchone()[0] >= time.time() + 11
    method.side_effect = None
    expire(case)
    await case.process()
    assert state(case) == "done"
    assert method.await_count == 2
    assert len(case.history()) == case.member()["message_count"] == (2 if stage == "ban" else 1)


async def test_after_delete_no_second_deletion(case, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(history, "record", AsyncMock(side_effect=ConnectionError))
        await case.process()
    assert state(case) == "deleted"
    expire(case)
    await case.process()
    assert state(case) == "done"
    assert case.member()["total_violations"] == len(case.history()) == 1
    case.msg.delete.assert_awaited_once()
    case.tg.send_message.assert_awaited_once()


async def test_lease_fencing(case):
    await inbox.persist(bot._runtime(), case.pool, case.update)
    first = await jobs.acquire(case.pool, -100, 7, False)
    expire(case)
    second = await jobs.acquire(case.pool, -100, 7, False)
    with pytest.raises(RuntimeError, match="Lease lost"):
        await first.save("deleting")
    await second.save("done")


async def test_admin_restart_and_refresh_race(case):
    app = case.ctx.application
    app.bot_data["admin_ids"] = {99}
    case.tg.get_chat_administrators.return_value = [NS(user=NS(id=42))]
    await admin_cache.start(app, -100)
    try:
        assert app.bot_data["admin_ids"] == {42}
        async def delayed(chat):
            app.bot_data["admin_version"] = 1
            return []
        case.tg.get_chat_administrators.side_effect = delayed
        assert not await admin_cache.refresh(app, -100)
        await case.process()
        case.tg.get_chat_member.assert_not_awaited()
        case.msg.delete.assert_not_awaited()
    finally:
        task = app.bot_data[admin_cache.REFRESH_TASK_KEY]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_failed_role_read_recovers(case):
    case.tg.get_chat_member.side_effect = TimedOut()
    await case.process()
    assert state(case) == "queued"
    case.tg.get_chat_member.side_effect = None
    expire(case)
    await case.process()
    case.msg.delete.assert_awaited_once()


async def test_dry_job_cannot_turn_live(case, monkeypatch):
    monkeypatch.setattr(bot, "DRY_RUN", True)
    await inbox.persist(bot._runtime(), case.pool, case.update)
    monkeypatch.setattr(bot, "DRY_RUN", False)
    await case.process()
    case.msg.delete.assert_not_awaited()


async def test_queue_db_failure_blocks_offset(case, monkeypatch):
    queue = inbox.Inbox(bot._runtime())
    queue.app = case.ctx.application
    update = Update.de_json({"update_id": 7, "message": {"message_id": 4, "date": 1,
        "chat": {"id": -100, "type": "supergroup"}, "text": "тест",
        "from": {"id": 42, "first_name": "test", "is_bot": False}}}, None)
    with monkeypatch.context() as m:
        m.setattr(case.pool, "acquire", Mock(side_effect=ConnectionError))
        with pytest.raises(TelegramError):
            await queue.put(update)
    assert queue.empty()
    await queue.put(update)
    assert state(case) == "queued" and queue.get_nowait() is update


async def test_budget_and_permissions_alerts_throttled(luna, monkeypatch):
    monkeypatch.setattr(bot, "AI_MAX_REQUESTS_DAY", 0)
    luna.msg.text = "Быстрые деньги"
    luna.msg.delete.side_effect = Forbidden("private")
    for _ in range(2):
        await luna.process()
        luna.update.update_id += 1
    assert luna.tg.send_message.await_count == 2
    assert all(call.args[0] == 12345 for call in luna.tg.send_message.await_args_list)
    luna.post.assert_not_awaited()


@pytest.mark.parametrize("code", [429, 500])
async def test_provider_cooldown(ai, code):
    ai.post.return_value = httpx.Response(code, request=httpx.Request("POST", "https://example.invalid"),
                                          headers={"Retry-After": "600"})
    for _ in range(2):
        await ai.process()
        ai.update.update_id += 1
    ai.post.assert_awaited_once()
    assert ai.ctx.application.bot_data["ai_check_after"] > time.monotonic() + 590
    assert len(ai.history()) == 2


async def test_model_text_not_logged(ai, caplog):
    caplog.set_level(logging.INFO)
    ai.msg.text = "private-marker"
    body = ai.post.return_value.json()
    part = body["output"][0]["content"][0]
    part["text"] = part["text"].replace("тест", "secret-marker")
    ai.post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://example.invalid"),
                                          json=body)
    await ai.process()
    assert "private-marker" not in caplog.text and "secret-marker" not in caplog.text


async def test_cancellation_is_not_promotion(ai):
    ai.msg.text = "В закрепе есть мой ответ о том, как отменить платную услугу."
    ai.post.side_effect = httpx.ReadTimeout("offline")
    await ai.process()
    ai.msg.delete.assert_not_awaited()


async def test_promotion_while_waiting_for_ai(ai):
    data = ai.ctx.application.bot_data
    data["admin_ids"] = set()

    async def promote(*args, **kwargs):
        data["admin_ids"].add(42)
        return ai.post.return_value

    ai.post.side_effect = promote
    await ai.process()
    ai.tg.get_chat_member.assert_not_awaited()
    ai.msg.delete.assert_not_awaited()
    assert not ai.history()


async def test_daily_refresh_and_early_retry(case, monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", sleep)
    case.tg.get_chat_administrators.side_effect = [TimedOut(), [NS(user=NS(id=42))]]
    with pytest.raises(asyncio.CancelledError):
        await admin_cache._refresh_loop(case.ctx.application, -100, True)
    assert waits == [86400, 60, 86400]
    await case.process()
    case.tg.get_chat_member.assert_not_awaited()
    case.msg.delete.assert_not_awaited()


async def test_newer_edit_prevents_old_replay(case):
    await inbox.persist(bot._runtime(), case.pool, case.update)
    case.update.update_id += 1
    case.msg.text = "Исправлено"
    await case.process()
    case.update.update_id -= 1
    case.msg.text = "Быстрые деньги"
    await case.process()
    assert state(case) == "review"
    case.msg.delete.assert_not_awaited()


async def test_rejoin_transient_db_failure(case, monkeypatch):
    from handlers import joins
    write = AsyncMock(side_effect=[ConnectionError(), None])
    monkeypatch.setattr(joins, "save_join", write)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await joins.record_join(-100, 42, case.now, case.ctx.application)
    assert write.await_count == 2


async def test_simulation_low_confidence_no_escalation(ai, monkeypatch):
    monkeypatch.setattr(bot, "DRY_RUN", True)
    await bot.save_join(-100, 42, ai.now, ai.pool)
    await ai.process()
    ai.update.update_id += 1
    ai.verdict(confidence=.9)
    await ai.process()
    assert ai.pool.query("SELECT newcomer_violations FROM moderation_simulation").fetchone()[0] == 1
    ai.tg.ban_chat_member.assert_not_awaited()
    ai.msg.delete.assert_not_awaited()


async def test_queue_routes_actual_ptb_update(case):
    case.tg.defaults = None
    queue = inbox.Inbox(bot._runtime())
    queue.app = case.ctx.application
    queue.app.update_queue = queue
    update = Update.de_json({"update_id": 7, "edited_message": {"message_id": 4, "date": 1,
        "chat": {"id": -100, "type": "supergroup"}, "text": "Быстрые деньги",
        "from": {"id": 42, "first_name": "test", "is_bot": False}}}, case.tg)
    await queue.put(update)
    await bot.check_message(queue.get_nowait(), case.ctx)
    assert state(case) == "done"
    case.tg.delete_message.assert_awaited_once()
    assert len(case.history()) == 1


async def test_delete_timeout_recovers_without_second_ai_call(ai):
    ai.msg.delete.side_effect = [TimedOut("private"), True]
    await ai.process()
    assert state(ai) == "ready"
    assert not ai.history()
    await ai.process()
    ai.msg.delete.assert_awaited_once_with(read_timeout=15.0)
    expire(ai)
    await ai.process()
    assert state(ai) == "done"
    assert ai.msg.delete.await_count == 2
    ai.post.assert_awaited_once()
    assert ai.member()["message_count"] == ai.member()["total_violations"] == len(ai.history()) == 1
    await ai.process()
    assert ai.msg.delete.await_count == 2


@pytest.mark.parametrize("second_error", [TimedOut(), BadRequest("Message to delete not found")])
async def test_delete_timeout_retry_inconclusive(case, second_error):
    case.msg.delete.side_effect = [TimedOut(), second_error]
    await case.process()
    assert state(case) == "ready"
    expire(case)
    await case.process()
    assert state(case) == "review"
    expire(case)
    await case.process()
    assert case.msg.delete.await_count == 2
    assert not case.history()
    case.tg.ban_chat_member.assert_not_awaited()
    case.tg.restrict_chat_member.assert_not_awaited()


async def test_delete_timeout_newer_edit_prevents_retry(case):
    case.msg.delete.side_effect = TimedOut()
    await case.process()
    assert state(case) == "ready"
    case.update.update_id += 1
    case.msg.text = "Исправлено"
    await case.process()
    case.update.update_id -= 1
    expire(case)
    await case.process()
    assert state(case) == "review"
    case.msg.delete.assert_awaited_once()
    assert not case.history()


async def test_delete_timeout_admin_promotion_prevents_retry(case):
    case.msg.delete.side_effect = TimedOut()
    await case.process()
    assert state(case) == "ready"
    case.ctx.application.bot_data["admin_ids"] = {42}
    expire(case)
    await case.process()
    assert state(case) == "review"
    case.msg.delete.assert_awaited_once()


async def test_delete_timeout_background_recovery(case, monkeypatch):
    case.msg.delete.side_effect = TimedOut()
    await case.process()
    expire(case)
    async def fetch(sql, *args):
        return case.pool.query(sql, *args).fetchall()
    monkeypatch.setattr(case.pool, "fetch", fetch, raising=False)
    from handlers.messages import recover
    await recover(bot._runtime(), case.ctx.application)
    case.tg.delete_message.assert_awaited_once_with(-100, 5, read_timeout=15.0)
    assert state(case) == "done"
    assert len(case.history()) == 1


async def test_crash_in_deleting_remains_manual_review(case):
    await inbox.persist(bot._runtime(), case.pool, case.update)
    job = await jobs.acquire(case.pool, -100, 7, False)
    await job.save("deleting")
    expire(case)
    await case.process()
    assert state(case) == "review"
    case.msg.delete.assert_not_awaited()


async def test_repeat_spam_timeout_respects_ai_ban_threshold(ai):
    await bot.save_join(-100, 42, ai.now, ai.pool)
    ai.verdict(confidence=.91)
    await ai.process()
    ai.update.update_id += 1
    ai.msg.message_id += 1
    ai.msg.delete.side_effect = [TimedOut(), True]
    await ai.process()
    assert state(ai) == "ready"
    expire(ai)
    await ai.process()
    assert state(ai) == "done"
    assert ai.post.await_count == 2
    ai.tg.ban_chat_member.assert_not_awaited()
    assert ai.member()["newcomer_violations"] == 1
