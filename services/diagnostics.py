import asyncio
import json
import logging
import time
import uuid

from telegram import Update
from telegram.error import Conflict
from telegram.ext import ContextTypes, filters
from telegram.request import HTTPXRequest

from config import constants

logger = logging.getLogger(__name__)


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


async def diagnostic_error(update, context, token):
    error = context.error
    if isinstance(error, Conflict):
        DIAG_STATE['conflicts'] += 1
        logger.error('DIAG_CONFLICT | instance=%s | count=%s | uptime_s=%s | '
                     'getUpdates interrupted by another request', DIAG_INSTANCE,
                     DIAG_STATE['conflicts'], int(time.monotonic() - DIAG_STARTED))
    else:
        detail = str(error).replace(token, '<redacted>')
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
