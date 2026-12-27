import logging

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.ext import ContextTypes

from database.members import save_join
from services import admin_cache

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
    try:
        await save_join(change.chat.id, change.new_chat_member.user.id, change.date,
                        context.application.bot_data['db'])
    except Exception:
        logger.exception('Failed to record joining member')


async def service_join(cfg, update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or message.chat_id != cfg.ALLOWED_CHAT_ID:
        return
    for user in message.new_chat_members:
        if user.is_bot:
            continue
        try:
            await save_join(message.chat_id, user.id, message.date,
                            context.application.bot_data['db'])
        except Exception:
            logger.exception('Failed to record service join')
