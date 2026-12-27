"""Administrator cache regressions: no network lookup per message and safe updates."""
from types import SimpleNamespace as NS

from telegram.constants import ChatMemberStatus as Status

import bot
from services import admin_cache


async def test_cached_regular_member_skips_telegram_role_lookup(case):
    case.ctx.application.bot_data[admin_cache.ADMIN_IDS_KEY] = {999}
    await case.process()
    case.tg.get_chat_member.assert_not_awaited()
    case.msg.delete.assert_awaited_once()


async def test_cached_admin_is_exempt_without_telegram_lookup(case):
    case.ctx.application.bot_data[admin_cache.ADMIN_IDS_KEY] = {42}
    await case.process()
    case.tg.get_chat_member.assert_not_awaited()
    case.msg.delete.assert_not_awaited()
    assert case.member() is None


async def test_role_events_update_cache_immediately(case):
    ids = {999}
    case.ctx.application.bot_data[admin_cache.ADMIN_IDS_KEY] = ids
    case.update.chat_member = NS(
        chat=case.update.effective_chat,
        date=case.now,
        old_chat_member=NS(status=Status.MEMBER),
        new_chat_member=NS(status=Status.ADMINISTRATOR, user=case.update.effective_user),
    )
    await bot.joined(case.update, case.ctx)
    assert 42 in ids
    case.update.chat_member.old_chat_member.status = Status.ADMINISTRATOR
    case.update.chat_member.new_chat_member.status = Status.MEMBER
    await bot.joined(case.update, case.ctx)
    assert 42 not in ids


async def test_refresh_failure_preserves_known_good_list(case):
    case.tg.get_chat_administrators.return_value = [NS(user=NS(id=42))]
    assert await admin_cache.refresh(case.ctx.application, -100)
    assert case.ctx.application.bot_data[admin_cache.ADMIN_IDS_KEY] == {42}
    case.tg.get_chat_administrators.side_effect = TimeoutError("offline")
    assert not await admin_cache.refresh(case.ctx.application, -100)
    assert case.ctx.application.bot_data[admin_cache.ADMIN_IDS_KEY] == {42}


async def test_unknown_admin_cache_uses_safe_fallback(case):
    case.ctx.application.bot_data[admin_cache.ADMIN_IDS_KEY] = None
    await case.process()
    case.tg.get_chat_member.assert_awaited_once()
