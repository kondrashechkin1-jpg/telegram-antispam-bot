"""Cache administrator IDs to avoid a Telegram API call for every message."""
import asyncio
import logging

from services.owner import incident
from telegram.constants import ChatMemberStatus

logger = logging.getLogger(__name__)

ADMIN_IDS_KEY = "admin_ids"
REFRESH_TASK_KEY = "admin_cache_refresh"
DAILY_SECONDS = 24 * 60 * 60
RETRY_SECONDS = 60
ADMIN_STATUSES = {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}


async def refresh(app, chat_id):
    """Keep a known-good snapshot if a scheduled refresh fails."""
    version = app.bot_data.get('admin_version', 0)
    try:
        members = await app.bot.get_chat_administrators(chat_id)
    except Exception as exc:
        logger.warning("ADMIN_CACHE_REFRESH_FAILED error=%s", type(exc).__name__)
        app.bot_data["admin_stale"] = True
        await incident(app, "telegram")
        return False
    if version != app.bot_data.get("admin_version", 0):
        return False  # A promotion arrived during the read. Keep the newer event.
    app.bot_data[ADMIN_IDS_KEY] = {member.user.id for member in members}
    app.bot_data["admin_stale"] = False
    logger.info("ADMIN_CACHE_READY count=%s", len(app.bot_data[ADMIN_IDS_KEY]))
    return True


async def _refresh_loop(app, chat_id, initial_ok):
    delay = DAILY_SECONDS if initial_ok else RETRY_SECONDS
    while True:
        await asyncio.sleep(delay)
        delay = DAILY_SECONDS if await refresh(app, chat_id) else RETRY_SECONDS


async def start(app, chat_id):
    # None means "unknown"; an empty set means "there are no administrators".
    app.bot_data[ADMIN_IDS_KEY] = None
    initial_ok = await refresh(app, chat_id)
    app.bot_data[REFRESH_TASK_KEY] = asyncio.create_task(
        _refresh_loop(app, chat_id, initial_ok))


def track_member_change(chat_id, update, context):
    """Reflect promotions and demotions immediately from chat_member updates."""
    change = update.chat_member
    if not change or change.chat.id != chat_id:
        return
    data = context.application.bot_data
    data["admin_version"] = data.get("admin_version", 0) + 1
    ids = data.get(ADMIN_IDS_KEY)
    if ids is None:
        return
    user_id = change.new_chat_member.user.id
    if change.new_chat_member.status in ADMIN_STATUSES:
        ids.add(user_id)
    else:
        ids.discard(user_id)


async def is_admin(update, context):
    ids = context.application.bot_data.get(ADMIN_IDS_KEY)
    if ids is not None:
        if update.effective_user.id in ids:
            return True
        if not context.application.bot_data.get("admin_stale"):
            return False
    # No snapshot or a failed refresh. Never guess privileges.
    logger.warning("ADMIN_CACHE_UNAVAILABLE | fallback=get_chat_member")
    member = await context.bot.get_chat_member(
        update.effective_chat.id, update.effective_user.id)
    return member.status in ADMIN_STATUSES
