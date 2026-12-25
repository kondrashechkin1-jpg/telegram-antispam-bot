"""Telegram anti-spam moderation with PostgreSQL and age-based penalties."""
import asyncio
import hashlib
import calendar
import html
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai import client, request
from moderation.context import build_message_context, extract_links
from moderation.patterns import (TG_RE, PROFILE_DEST_RE, PROFILE_LINK_RE, PROMO_CONTEXT_RE,
                                 CTA_RE, SALES_RE, DM_RE, OLD_PATTERNS, MENTION_RE)
import ai_support
from config import constants, settings
from config.constants import (
    AI_MAX_BODY_CHARS, DIAG_BUILD, HISTORY_RETENTION_DAYS, MUTE_HOURS,
    NEWCOMER_HOURS, NOTICE_TTL_SECONDS, VIOLATION_RESET_DAYS,
)
from config.settings import AI_MAX_REQUESTS_DAY, AI_MAX_REQUESTS_MONTH, AI_MONTHLY_RESERVED_USD_LIMIT
import asyncpg
import httpx
from telegram import ChatPermissions, Update, __version__ as PTB_VERSION
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import Conflict
from telegram.ext import ApplicationBuilder, ChatMemberHandler, ContextTypes, MessageHandler, TypeHandler, filters
from telegram.request import HTTPXRequest

from database import migrations, history, simulation, members, budget
from database import pool as db_pool
from database.members import save_join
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

DIAG_INSTANCE = uuid.uuid4().hex[:8]
DIAG_STARTED = time.monotonic()
DIAG_STATE = {'poll_ok': 0, 'poll_errors': 0, 'received': 0, 'conflicts': 0}


class DiagnosticRequest(HTTPXRequest):
    """Observe the existing polling request; never start a second poller."""

    async def do_request(self, *args, **kwargs):
        started = time.monotonic()
        try:
            status, payload = await super().do_request(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            DIAG_STATE['poll_errors'] += 1
            logger.error('DIAG_POLL | instance=%s | transport_error=%s',
                         DIAG_INSTANCE, type(exc).__name__)
            raise
        DIAG_STATE['poll_ok' if status == 200 else 'poll_errors'] += 1
        count = '-'
        try:
            result = json.loads(payload).get('result')
            if isinstance(result, list):
                count = len(result)
        except (ValueError, TypeError, AttributeError):
            pass
        logger.info('DIAG_POLL | instance=%s | http=%s | updates=%s | seconds=%.1f',
                    DIAG_INSTANCE, status, count, time.monotonic() - started)
        return status, payload


async def trace_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs in group -1 before the existing moderation handlers in group 0."""
    DIAG_STATE['received'] += 1
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    kind = next((name for name in (
        'message', 'edited_message', 'channel_post', 'edited_channel_post',
        'chat_member', 'my_chat_member', 'callback_query', 'chat_join_request'
    ) if getattr(update, name, None) is not None), 'other')
    # Match the moderation handler's routing filter without consuming the update.
    routed = bool((filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION)
                   & ~filters.COMMAND).check_update(update))
    logger.info('DIAG_RX | instance=%s | update=%s | kind=%s | chat=%s | chat_type=%s | '
                'user=%s | is_bot=%s | msg=%s | moderation_route=%s',
                DIAG_INSTANCE, update.update_id, kind, getattr(chat, 'id', None),
                getattr(chat, 'type', None), getattr(user, 'id', None),
                getattr(user, 'is_bot', None), getattr(message, 'message_id', None), routed)


async def diagnostic_error(update, context):
    error = context.error
    if isinstance(error, Conflict):
        DIAG_STATE['conflicts'] += 1
        logger.error('DIAG_CONFLICT | instance=%s | count=%s | uptime_s=%s | '
                     'getUpdates interrupted by another request', DIAG_INSTANCE,
                     DIAG_STATE['conflicts'], int(time.monotonic() - DIAG_STARTED))
    else:
        detail = str(error).replace(BOT_TOKEN, '<redacted>')
        logger.error('DIAG_ERROR | instance=%s | update=%s | type=%s | detail=%s',
                     DIAG_INSTANCE, getattr(update, 'update_id', None),
                     type(error).__name__, detail)


async def diagnostic_heartbeat(app):
    while True:
        await asyncio.sleep(constants.HEARTBEAT_SECONDS)
        logger.info('DIAG_ALIVE | instance=%s | uptime_s=%s | poll_ok=%s | poll_errors=%s | '
                    'received=%s | conflicts=%s | queued=%s', DIAG_INSTANCE,
                    int(time.monotonic() - DIAG_STARTED), DIAG_STATE['poll_ok'],
                    DIAG_STATE['poll_errors'], DIAG_STATE['received'],
                    DIAG_STATE['conflicts'], app.update_queue.qsize())

def _runtime():
    # Keep evaluation overrides and the injectable clock local to this entry point.
    return settings.Runtime(
        BOT_TOKEN, DATABASE_URL, ALLOWED_CHAT_ID, DRY_RUN, TEST_ADMINS,
        TEST_FORCE_REGULAR, TEST_FORCE_REGULAR_USER_ID, TEST_FORCE_REGULAR_CHAT_ID,
        AI_SHADOW_ENABLED, AI_MODERATION_ENABLED, OPENAI_API_KEY, AI_MODEL,
        datetime, AI_MAX_REQUESTS_DAY, AI_MAX_REQUESTS_MONTH, AI_MONTHLY_RESERVED_USD_LIMIT,
    )


def build_ai_request(context_data):
    return request.build_ai_request(context_data, AI_MODEL)


async def ai_shadow_check(message, body, update_id, app, *, client_factory=None):
    return await client.ai_shadow_check(_runtime(), message, body, update_id, app,
                                        client_factory=client_factory)


async def cleanup_history_loop(app):
    # Delete detailed evidence after 30 days; never touch member counters.
    while True:
        try:
            result = await history.cleanup(app.bot_data['db'])
            logger.info('HISTORY_CLEANUP | %s', result)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('History cleanup failed')
        await asyncio.sleep(constants.CLEANUP_INTERVAL_SECONDS)


async def migrate_schema(conn):
    await migrations.migrate_schema(conn, DRY_RUN, ALLOWED_CHAT_ID)


async def init_db(app):
    logger.info('DIAG_STAGE | instance=%s | stage=db_connect', DIAG_INSTANCE)
    await db_pool.connect(app, DATABASE_URL, migrate_schema)
    logger.info('PostgreSQL connected | DRY_RUN=%s | TEST_ADMINS=%s', DRY_RUN, TEST_ADMINS)
    if AI_MODERATION_ENABLED or AI_SHADOW_ENABLED:
        await ai_support.available(app, AI_MODEL, OPENAI_API_KEY)
    logger.info('DIAG_READY | instance=%s | bot_id=%s | username=%s | chat=%s | '
                'DRY_RUN=%s | TEST_ADMINS=%s', DIAG_INSTANCE, app.bot.id,
                app.bot.username, ALLOWED_CHAT_ID, DRY_RUN, TEST_ADMINS)
    app.bot_data['diag_heartbeat'] = asyncio.create_task(diagnostic_heartbeat(app))
    app.bot_data['history_cleanup'] = asyncio.create_task(cleanup_history_loop(app))


async def close_db(app):
    for task_name in ('diag_heartbeat', 'history_cleanup'):
        task = app.bot_data.pop(task_name, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    logger.info('DIAG_STOP | instance=%s', DIAG_INSTANCE)
    await db_pool.close(app)


async def joined(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.chat_member
    if not change or change.chat.id != ALLOWED_CHAT_ID:
        return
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


async def service_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or message.chat_id != ALLOWED_CHAT_ID:
        return
    for user in message.new_chat_members:
        if user.is_bot:
            continue
        try:
            await save_join(message.chat_id, user.id, message.date,
                            context.application.bot_data['db'])
        except Exception:
            logger.exception('Failed to record service join')


def assess(message, body, record):
    links = extract_links(message, body)
    tg_link = any(TG_RE.search(link) for link in links)
    has_link = bool(links)
    profile_destination = bool(PROFILE_DEST_RE.search(body))
    profile_cta = bool(PROFILE_LINK_RE.search(body)) or (profile_destination and bool(PROMO_CONTEXT_RE.search(body)))
    cta = bool(CTA_RE.search(body)) or profile_cta
    sales = bool(SALES_RE.search(body))
    dm = bool(DM_RE.search(body))
    old = any(p.search(body) for p in OLD_PATTERNS)
    mentions = bool(MENTION_RE.search(body))
    score = (4 if old else 0) + (2 if has_link else 0) + (2 if tg_link else 0)
    score += (3 if cta else 0) + (2 if profile_cta else 0) + (2 if sales else 0) + (2 if dm else 0)
    joined_at = record['joined_at']
    if joined_at and timedelta(0) <= datetime.now(timezone.utc) - joined_at < timedelta(hours=constants.NEWCOMER_HOURS):
        score += 1
    if record['message_count'] == 1 and has_link:
        score += 1
    # This is a heuristic, NOT a definitive determination of advertising.
    obvious_ad = (cta and (has_link or mentions) and (sales or tg_link or has_link)) or (dm and sales and has_link)
    reasons = f'old={old}, link={has_link}, telegram={tg_link}, cta={cta}, profile_cta={profile_cta}, sales={sales}, dm={dm}, mention={mentions}'
    return score, obvious_ad, old, reasons


def force_regular_for(chat_id, user_id):
    return (TEST_FORCE_REGULAR and TEST_FORCE_REGULAR_USER_ID > 0
            and TEST_FORCE_REGULAR_CHAT_ID < 0
            and chat_id == TEST_FORCE_REGULAR_CHAT_ID == ALLOWED_CHAT_ID
            and user_id == TEST_FORCE_REGULAR_USER_ID)


def effective_newcomer(record, chat_id, user_id):
    # Status depends ONLY on current membership age, never on first violation.
    return not force_regular_for(chat_id, user_id) and newcomer_on_first_violation(record)


def newcomer_on_first_violation(record):
    joined_at = record['joined_at']
    if joined_at is None:
        return False  # Unknown join date: safer long-term-member rules.
    age = datetime.now(timezone.utc) - joined_at
    return timedelta(0) <= age < timedelta(hours=NEWCOMER_HOURS)


def active_regular_violations(record, now):
    last = record['last_violation_at']
    if last is None or now - last >= timedelta(days=VIOLATION_RESET_DAYS):
        return 0
    return record['violations']


def action_for(violations, newcomer):
    if newcomer:
        return 'delete_and_ban' if violations >= 2 else 'delete_only_new'
    if violations == 1:
        return 'delete_and_warn_regular_first'
    if violations == 2:
        return 'delete_and_warn_regular'
    return 'delete_and_mute'


def user_mention(user):
    safe_name = html.escape(user.full_name or 'Участник')
    return f'<a href="tg://user?id={user.id}">{safe_name}</a>'


def notice_for(action, mention):
    # Newcomer moderation is intentionally silent: delete on first violation,
    # delete + ban on the second, without chat notices.
    if action == 'delete_external_reply_unseen':
        return f'{mention}, удалил твое сообщение, возможно это реклама.'
    if action == 'delete_and_warn_regular_first':
        return f'Поймал за рекламой {mention}. Сообщение удалено, это первое предупреждение.'
    if action == 'delete_and_warn_regular':
        return (f'Поймал за рекламой {mention}. Пока почистил за ним следы, '
                'но в следующий раз засуну кляп в рот на 24 часа. Тебе такое нравится? 🥰')
    if action == 'delete_and_mute':
        return (f'Я медленно вставляю кляп в твой рот на 24 часа, {mention}. '
                'Не рекламируй тут, пожалуйста :(')
    return None


async def delete_notice_later(bot, chat_id, message_id):
    await asyncio.sleep(NOTICE_TTL_SECONDS)
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        logger.exception('Could not remove temporary notice %s', message_id)


async def send_notice(context, chat_id, user, action):
    notice = notice_for(action, user_mention(user))
    if not notice:
        return
    try:
        sent = await context.bot.send_message(chat_id, notice, parse_mode=ParseMode.HTML)
        # Mute notice stays in chat; all other notices disappear after 60 seconds.
        if action != 'delete_and_mute':
            context.application.create_task(delete_notice_later(context.bot, chat_id, sent.message_id))
    except Exception:
        logger.exception('Failed to send moderation notice | action=%s', action)


async def check_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or user.is_bot or chat.id != ALLOWED_CHAT_ID:
        reason = ('missing_message_chat_user' if not message or not chat or not user
                  else 'bot_sender' if user.is_bot else 'wrong_chat')
        logger.info('DIAG_SKIP | instance=%s | update=%s | reason=%s',
                    DIAG_INSTANCE, update.update_id, reason)
        return
    try:
        logger.info('DIAG_STAGE | instance=%s | update=%s | stage=get_chat_member',
                    DIAG_INSTANCE, update.update_id)
        member = await context.bot.get_chat_member(chat.id, user.id)
        is_admin = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        if is_admin and not TEST_ADMINS:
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
        score, obvious_ad, old, reasons = assess(message, body, record)
        suspicious = old or score >= constants.SPAM_SCORE_THRESHOLD or obvious_ad
        newcomer = effective_newcomer(record, chat.id, user.id)
        message_context = build_message_context(message, body)
        external_unseen = (message_context['has_external_reply']
                           and not bool(message_context['visible_quote']))

        # Telegram can show an external-reply preview to users without exposing its
        # text to the Bot API. For regular members, remove such messages without a
        # violation and explain why. Newcomers keep the normal violation ladder.
        if external_unseen and not newcomer:
            logger.info('DIAG_DECISION | instance=%s | update=%s | score=%s | suspicious=%s | '
                        'quote_only=False | source=external_reply_guard | '
                        'external_reply_unseen=True | regular_no_violation=True',
                        DIAG_INSTANCE, update.update_id, score, False)
            if DRY_RUN:
                logger.warning('EXTERNAL_REPLY_SIMULATION | update=%s | user=%s | '
                               'would_delete=1 | violation=0 | would_notice=1 | NO_ACTION',
                               update.update_id, user.id)
                return
            try:
                await message.delete()
            except Exception:
                logger.exception('Failed to delete unseen external reply %s', message.message_id)
                return
            logger.info('EXTERNAL_REPLY_DELETED | update=%s | user=%s | violation=0',
                        update.update_id, user.id)
            if is_admin:
                logger.info('Admin test: external reply deletion only, no notice')
                return
            await send_notice(context, chat.id, user, 'delete_external_reply_unseen')
            return

        # Single AI call. When AI is enabled for moderation, use its verdict
        # instead of independently applying the heuristic to the same message.
        ai_result = None
        ai_context = None
        quote_only = False
        source = 'heuristic'
        if external_unseen and newcomer:
            # The hidden external content cannot be inspected, so newcomers are
            # handled by the standard first/second-violation policy without AI.
            suspicious = True
            source = 'external_reply_guard'
            reasons = 'external_reply_unseen=True; newcomer_policy=standard_violation'
        else:
            if AI_MODERATION_ENABLED and OPENAI_API_KEY:
                ai_verdict = await ai_shadow_check(message, body, update.update_id, context.application)
                if ai_verdict:
                    ai_result, ai_context = ai_verdict
            elif AI_SHADOW_ENABLED and OPENAI_API_KEY:
                context.application.create_task(
                    ai_shadow_check(message, body, update.update_id, context.application),
                    update=update)

            if ai_result is not None:
                source = 'ai'
                # Forwarded advertising is published message content.
                # An ordinary reply preview alone is NOT a visible advertising quote.
                # For the user's own text, require both a spam classification and
                # promotional intent. This prevents contradictory model outputs such as
                # message_spam=True + intentional_promotion=False from deleting normal
                # complaints or discussions about spam.
                own_spam = (ai_result['message_spam']
                            and ai_result['intentional_promotion'])
                visible_quote = bool(ai_context['visible_quote'])
                quote_spam = visible_quote and ai_result['quoted_spam']
                # Intent is the decisive guard for a visible quote. This deliberately
                # survives a contradictory quoted_spam=False result when the model has
                # already concluded that the author is intentionally promoting it.
                promoted_quote = visible_quote and ai_result['intentional_promotion']
                suspicious = own_spam or promoted_quote
                # A visible advertising quote used for criticism/reporting is removed
                # from the chat, but does not count as a violation.
                quote_only = quote_spam and not own_spam and not ai_result['intentional_promotion']
                if ai_result['message_spam'] and not ai_result['intentional_promotion']:
                    logger.warning('AI_MESSAGE_INCONSISTENT | update=%s | message_spam=True | '
                                   'intentional_promotion=False | treating_own_text_as_spam=False',
                                   update.update_id)
                if visible_quote and ai_result['intentional_promotion'] and not ai_result['quoted_spam']:
                    logger.warning('AI_QUOTE_INCONSISTENT | update=%s | quoted_spam=False | '
                                   'intentional_promotion=True | treating_as_promoted_quote=True',
                                   update.update_id)
                reasons = ('ai: ' + ai_result['reason'])[:constants.HISTORY_REASON_CHARS]
        logger.info('DIAG_DECISION | instance=%s | update=%s | score=%s | suspicious=%s | '
                    'quote_only=%s | source=%s | %s',
                    DIAG_INSTANCE, update.update_id, score, suspicious, quote_only, source, reasons)
        if quote_only:
            if DRY_RUN:
                logger.warning('AI_QUOTE_SIMULATION | update=%s | user=%s | would_delete=1 | '
                               'violation=0 | NO_ACTION', update.update_id, user.id)
            else:
                try:
                    await message.delete()
                    logger.info('AI_QUOTE_DELETED | update=%s | user=%s | violation=0',
                                update.update_id, user.id)
                except Exception:
                    logger.exception('Failed to delete quote-only message %s', message.message_id)
            return
        if not suspicious:
            logger.info('DIAG_SKIP | instance=%s | update=%s | reason=not_spam',
                        DIAG_INSTANCE, update.update_id)
            return
        next_violations = ((record['newcomer_violations'] if newcomer else
                            active_regular_violations(record, datetime.now(timezone.utc))) + 1)
        proposed_action = action_for(next_violations, newcomer)
        logger.warning('Spam candidate | user=%s | msg=%s | score=%s | obvious_ad=%s | %s | '
                       'next_violation=%s | newcomer=%s | proposed_action=%s | DRY_RUN=%s',
                       user.id, message.message_id, score, obvious_ad, reasons,
                       next_violations, newcomer, proposed_action, DRY_RUN)
        if DRY_RUN:
            # Simulated counters never modify production counters or history.
            async with pool.acquire() as conn:
                async with conn.transaction():
                    sim = await simulation.lock(conn, chat.id, user.id)
                    now = datetime.now(timezone.utc)
                    simulated_count = ((sim['newcomer_violations'] if newcomer else
                                        active_regular_violations(sim, now)) + 1)
                    await simulation.increment(conn, chat.id, user.id, newcomer, simulated_count, now)
            logger.warning('SIMULATION | user=%s | simulated_violation=%s | newcomer=%s | '
                           'proposed_action=%s | NO deletion, mute, ban or notice',
                           user.id, simulated_count, newcomer,
                           action_for(simulated_count, newcomer))
            return
        try:
            await message.delete()
        except Exception:
            logger.exception('Could not delete message %s; no penalty recorded', message.message_id)
            return
        if is_admin:
            logger.info('Admin test: deletion only, no penalties or notices')
            return
        # Atomic counters and audit record. Only record confirmed deletions.
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await history.lock_member(conn, chat.id, user.id)
                locked_newcomer = effective_newcomer(row, chat.id, user.id)
                now = datetime.now(timezone.utc)
                violations = ((row['newcomer_violations'] if locked_newcomer else
                               active_regular_violations(row, now)) + 1)
                await history.increment(conn, chat.id, user.id, locked_newcomer, violations, now)
                action = action_for(violations, locked_newcomer)
                expires_at = (now + timedelta(hours=MUTE_HOURS)
                              if action == 'delete_and_mute' else None)
                sanction = action in ('delete_and_ban', 'delete_and_mute')
                history_id = await history.record(
                    conn, chat.id, user.id, message.message_id, body, reasons, source, action,
                    now, expires_at, sanction, ai_result['confidence'] if ai_result is not None else None)
        logger.info('Deleted | user=%s | violations=%s | newcomer=%s | action=%s',
                    user.id, violations, locked_newcomer, action)
        status = 'success'
        try:
            if action == 'delete_and_ban':
                await context.bot.ban_chat_member(chat.id, user.id, revoke_messages=False)
            elif action == 'delete_and_mute':
                await context.bot.restrict_chat_member(
                    chat.id, user.id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=datetime.now(timezone.utc) + timedelta(hours=MUTE_HOURS),
                    use_independent_chat_permissions=True,
                )
        except Exception:
            logger.exception('Failed to enforce %s | user=%s', action, user.id)
            status = 'failed'
        if sanction:
            await history.finish(pool, history_id, status)
            if status == 'failed':
                return  # Do not announce a punishment that failed.
        await send_notice(context, chat.id, user, action)
    except Exception:
        logger.exception('Message processing failed | chat=%s | user=%s', chat.id, user.id)


def main():
    logger.info('DIAG_BOOT | build=%s | instance=%s | file=%s | sha256=%s | pid=%s | '
                'ptb=%s | deployment=%s | commit=%s', DIAG_BUILD, DIAG_INSTANCE,
                Path(__file__).name, hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12],
                os.getpid(), PTB_VERSION, settings.deployment_id(),
                settings.commit_sha()[:12])
    app = (ApplicationBuilder().token(BOT_TOKEN)
           .get_updates_request(DiagnosticRequest(connection_pool_size=1))
           .post_init(init_db).post_shutdown(close_db).build())
    app.add_handler(TypeHandler(Update, trace_update), group=-1)
    app.add_error_handler(diagnostic_error)
    app.add_handler(ChatMemberHandler(joined, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.StatusUpdate.NEW_CHAT_MEMBERS, service_join))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
                                   check_message))
    logger.info('AI_CONFIG | shadow=%s | moderation=%s | key_present=%s | model=%s | monthly_request_cap=%s',
                AI_SHADOW_ENABLED, AI_MODERATION_ENABLED, bool(OPENAI_API_KEY), AI_MODEL, AI_MAX_REQUESTS_MONTH)
    logger.info('Starting | chat=%s | DRY_RUN=%s | newcomer=%sh | mute=%sh | force_regular=%s | test_user=%s | test_chat=%s',
                ALLOWED_CHAT_ID, DRY_RUN, NEWCOMER_HOURS, MUTE_HOURS,
                TEST_FORCE_REGULAR, TEST_FORCE_REGULAR_USER_ID, TEST_FORCE_REGULAR_CHAT_ID)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
