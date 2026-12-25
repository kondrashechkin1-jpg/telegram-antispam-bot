"""New and edited messages share the same effective_message pipeline."""
import logging

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.ext import ContextTypes

from database import members
from moderation.decision import decide
from moderation.enforcement import execute
from services.diagnostics import DIAG_INSTANCE

logger = logging.getLogger(__name__)


async def check_message(cfg, update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or user.is_bot or chat.id != cfg.ALLOWED_CHAT_ID:
        reason = ('missing_message_chat_user' if not message or not chat or not user
                  else 'bot_sender' if user.is_bot else 'wrong_chat')
        logger.info('DIAG_SKIP | instance=%s | update=%s | reason=%s',
                    DIAG_INSTANCE, update.update_id, reason)
        return
    decision = None
    try:
        logger.info('DIAG_STAGE | instance=%s | update=%s | stage=get_chat_member',
                    DIAG_INSTANCE, update.update_id)
        member = await context.bot.get_chat_member(chat.id, user.id)
        is_admin = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        if is_admin and not cfg.TEST_ADMINS:
            logger.info('DIAG_SKIP | instance=%s | update=%s | reason=admin_exempt',
                        DIAG_INSTANCE, update.update_id)
            return
        body = message.text or message.caption or ''
        if not body:
            logger.info('DIAG_SKIP | instance=%s | update=%s | reason=no_text_or_caption',
                        DIAG_INSTANCE, update.update_id)
            return
        pool = context.application.bot_data['db']
        logger.info('DIAG_STAGE | instance=%s | update=%s | stage=db_record',
                    DIAG_INSTANCE, update.update_id)
        record = await members.claim_message(pool, chat.id, user.id, update.update_id)
        if record is None:
            return
        decision = await decide(cfg, update, context, body, record)
        await execute(cfg, update, context, body, record, is_admin, decision)
    except Exception as exc:
        if decision and not decision.error:
            decision.error = type(exc).__name__
        logger.exception('Message processing failed | chat=%s | user=%s', chat.id, user.id)
    return decision
