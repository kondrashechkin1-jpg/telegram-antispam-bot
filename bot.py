"""Telegram entry point and compatibility functions used by evaluation."""
import asyncio
import hashlib
import logging
import os
from datetime import datetime
from datetime import timezone as timezone
from pathlib import Path

import asyncpg as asyncpg
from telegram import Update
from telegram import __version__ as PTB_VERSION
from telegram.ext import (
    ApplicationBuilder,
    ChatMemberHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from ai import client, request
from ai.availability import available
from config import constants, settings
from config.constants import AI_MAX_BODY_CHARS as AI_MAX_BODY_CHARS
from config.constants import (
    DIAG_BUILD,
    MUTE_HOURS,
    NEWCOMER_HOURS,
)
from config.constants import HISTORY_RETENTION_DAYS as HISTORY_RETENTION_DAYS
from config.constants import NOTICE_TTL_SECONDS as NOTICE_TTL_SECONDS
from config.constants import VIOLATION_RESET_DAYS as VIOLATION_RESET_DAYS
from config.settings import (
    AI_MAX_REQUESTS_DAY,
    AI_MAX_REQUESTS_MONTH,
    AI_MONTHLY_RESERVED_USD_LIMIT,
)
from database import migrations
from database import pool as db_pool
from database.members import save_join as save_join
from handlers import joins, messages
from moderation import heuristics, policy
from moderation.context import build_message_context as build_message_context
from moderation.context import extract_links as extract_links
from moderation.policy import action_for as action_for
from moderation.policy import active_regular_violations as active_regular_violations
from services import diagnostics
from services import admin_cache, inbox
from services.owner import incident
from services.diagnostics import (
    DIAG_INSTANCE,
    DiagnosticRequest,
    diagnostic_heartbeat,
    trace_update,
)
from services.maintenance import cleanup_history_loop
from services.notices import delete_notice_later as delete_notice_later
from services.notices import notice_for as notice_for
from services.notices import user_mention as user_mention

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logging.getLogger('httpx').setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Keep bot.* as the live compatibility interface for evaluation and test overrides.
_initial = settings.load_settings()
BOT_TOKEN = _initial.BOT_TOKEN
DATABASE_URL = _initial.DATABASE_URL
ALLOWED_CHAT_ID = _initial.ALLOWED_CHAT_ID
DRY_RUN = _initial.DRY_RUN
TEST_ADMINS = _initial.TEST_ADMINS
TEST_FORCE_REGULAR = _initial.TEST_FORCE_REGULAR
TEST_FORCE_REGULAR_USER_ID = _initial.TEST_FORCE_REGULAR_USER_ID
TEST_FORCE_REGULAR_CHAT_ID = _initial.TEST_FORCE_REGULAR_CHAT_ID
AI_SHADOW_ENABLED = _initial.AI_SHADOW_ENABLED
AI_MODERATION_ENABLED = _initial.AI_MODERATION_ENABLED
OPENAI_API_KEY = _initial.OPENAI_API_KEY
AI_MODEL = _initial.AI_MODEL
del _initial


def _runtime():
    # Keep evaluation overrides and the injectable clock local to this entry point.
    return settings.Runtime(
        BOT_TOKEN=BOT_TOKEN,
        DATABASE_URL=DATABASE_URL,
        ALLOWED_CHAT_ID=ALLOWED_CHAT_ID,
        DRY_RUN=DRY_RUN,
        TEST_ADMINS=TEST_ADMINS,
        TEST_FORCE_REGULAR=TEST_FORCE_REGULAR,
        TEST_FORCE_REGULAR_USER_ID=TEST_FORCE_REGULAR_USER_ID,
        TEST_FORCE_REGULAR_CHAT_ID=TEST_FORCE_REGULAR_CHAT_ID,
        AI_SHADOW_ENABLED=AI_SHADOW_ENABLED,
        AI_MODERATION_ENABLED=AI_MODERATION_ENABLED,
        OPENAI_API_KEY=OPENAI_API_KEY,
        AI_MODEL=AI_MODEL,
        datetime=datetime,
        AI_MAX_REQUESTS_DAY=AI_MAX_REQUESTS_DAY,
        AI_MAX_REQUESTS_MONTH=AI_MAX_REQUESTS_MONTH,
        AI_MONTHLY_RESERVED_USD_LIMIT=AI_MONTHLY_RESERVED_USD_LIMIT,
    )


def build_ai_request(context_data):
    return request.build_ai_request(context_data, AI_MODEL)


async def ai_shadow_check(message, body, update_id, app, *, client_factory=None):
    return await client.ai_shadow_check(_runtime(), message, body, update_id, app,
                                        client_factory=client_factory)


async def migrate_schema(conn):
    await migrations.migrate_schema(conn, DRY_RUN, ALLOWED_CHAT_ID)


async def init_db(app):
    logger.info('DIAG_STAGE | instance=%s | stage=db_connect', DIAG_INSTANCE)
    try:
        await db_pool.connect(app, DATABASE_URL, migrate_schema)
    except Exception:
        await incident(app, "storage")
        raise
    logger.info('PostgreSQL connected | DRY_RUN=%s | TEST_ADMINS=%s', DRY_RUN, TEST_ADMINS)
    if AI_MODERATION_ENABLED or AI_SHADOW_ENABLED:
        await available(app, AI_MODEL, OPENAI_API_KEY)
    await admin_cache.start(app, ALLOWED_CHAT_ID)
    logger.info("DIAG_READY instance=%s dry=%s test_admins=%s", DIAG_INSTANCE, DRY_RUN, TEST_ADMINS)
    app.bot_data['recovery'] = asyncio.create_task(messages.recovery_loop(_runtime(), app))
    app.bot_data['diag_heartbeat'] = asyncio.create_task(diagnostic_heartbeat(app))
    app.bot_data['history_cleanup'] = asyncio.create_task(cleanup_history_loop(app))


async def close_db(app):
    for task_name in ('recovery', 'diag_heartbeat', 'history_cleanup', admin_cache.REFRESH_TASK_KEY):
        task = app.bot_data.pop(task_name, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    logger.info('DIAG_STOP | instance=%s', DIAG_INSTANCE)
    await db_pool.close(app)


def assess(message, body, record):
    return heuristics.assess(message, body, record, datetime)


def effective_newcomer(record, chat_id, user_id):
    return policy.effective_newcomer(_runtime(), record, chat_id, user_id)


def newcomer_on_first_violation(record):
    return policy.newcomer_on_first_violation(_runtime(), record)


def force_regular_for(chat_id, user_id):
    return policy.force_regular_for(_runtime(), chat_id, user_id)


async def diagnostic_error(update, context):
    await diagnostics.diagnostic_error(update, context, BOT_TOKEN)


async def joined(update, context):
    await joins.joined(_runtime(), update, context)


async def service_join(update, context):
    await joins.service_join(_runtime(), update, context)


async def check_message(update, context):
    await messages.check_message(_runtime(), update, context)


def main():
    logger.info('DIAG_BOOT | build=%s | instance=%s | file=%s | sha256=%s | pid=%s | '
                'ptb=%s | deployment=%s | commit=%s', DIAG_BUILD, DIAG_INSTANCE,
                Path(__file__).name, hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12],
                os.getpid(), PTB_VERSION, settings.deployment_id(),
                settings.commit_sha()[:12])
    queue = inbox.Inbox(_runtime())
    app = (ApplicationBuilder().token(BOT_TOKEN).update_queue(queue)
           .get_updates_request(DiagnosticRequest(connection_pool_size=1))
           .post_init(init_db).post_shutdown(close_db).build())
    queue.app = app
    app.add_handler(TypeHandler(Update, trace_update), group=-1)
    app.add_error_handler(diagnostic_error)
    app.add_handler(ChatMemberHandler(joined, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.StatusUpdate.NEW_CHAT_MEMBERS, service_join))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
                                   check_message))
    logger.info('AI_CONFIG | shadow=%s | moderation=%s | key_present=%s | model=%s | monthly_request_cap=%s',
                AI_SHADOW_ENABLED, AI_MODERATION_ENABLED, bool(OPENAI_API_KEY),
                AI_MODEL if AI_MODEL in (constants.LUNA_MODEL, constants.NANO_MODEL) else "unknown", AI_MAX_REQUESTS_MONTH)
    logger.info("Starting DRY_RUN=%s newcomer=%sh mute=%sh", DRY_RUN, NEWCOMER_HOURS, MUTE_HOURS)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
