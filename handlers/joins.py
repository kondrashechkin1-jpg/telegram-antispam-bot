import asyncio
import logging

import asyncpg

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.ext import ContextTypes

from database.members import save_join
from services import admin_cache
from services.owner import incident

logger = logging.getLogger(__name__)


async def joined(cfg, update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.chat_member
    if not change or change.chat.id != cfg.ALLOWED_CHAT_ID:
        return
    # Promotions/demotions also arrive when both old and new statuses are active.
    admin_cache.track_member_change(cfg.ALLOWED_CHAT_ID, update, context)
    active = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER,
              ChatMemberStatus.RESTRICTED}
    before, after = change.old_chat_member.status, change.new_chat_member.status
    if after not in active or before in active:
        return
    await record_join(change.chat.id, change.new_chat_member.user.id, change.date, context.application)


async def record_join(chat_id, user_id, date, app):
    # The monotone join upsert is safe even if commit acknowledgement was lost.
    for attempt in range(3):
        try:
            await save_join(chat_id, user_id, date, app.bot_data["db"])
            return
        except (ConnectionError, TimeoutError, asyncpg.PostgresConnectionError):
            if attempt < 2:
                await asyncio.sleep(0.25 * (2 ** attempt))
        except Exception:
            break
    logger.error("JOIN_STORAGE_FAILURE")
    await incident(app, "storage")


async def service_join(cfg, update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or message.chat_id != cfg.ALLOWED_CHAT_ID:
        return
    for user in message.new_chat_members:
        if user.is_bot:
            continue
        await record_join(message.chat_id, user.id, message.date, context.application)
