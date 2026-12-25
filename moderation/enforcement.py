import logging
from datetime import timedelta, timezone

from telegram import ChatPermissions

from config.constants import MUTE_HOURS
from database import history
from services.diagnostics import DIAG_INSTANCE
from services.notices import send_notice

from .decision import Decision
from .policy import action_for, active_regular_violations
from .violations import register, simulate

logger = logging.getLogger(__name__)


async def execute(cfg, update, context, body, record, is_admin, decision: Decision):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    pool = context.application.bot_data['db']
    newcomer, score = decision.newcomer, decision.score
    obvious_ad, reasons = decision.obvious_ad, decision.reason
    if decision.planned == "delete_external_reply_unseen":
        if cfg.DRY_RUN:
            logger.warning('EXTERNAL_REPLY_SIMULATION | update=%s | user=%s | '
                           'would_delete=1 | violation=0 | would_notice=1 | NO_ACTION',
                           update.update_id, user.id)
            return
        try:
            await message.delete()
            decision.executed = "delete"
        except Exception as exc:
            decision.error = type(exc).__name__
            logger.exception('Failed to delete unseen external reply %s', message.message_id)
            return
        logger.info('EXTERNAL_REPLY_DELETED | update=%s | user=%s | violation=0',
                    update.update_id, user.id)
        if is_admin:
            logger.info('Admin test: external reply deletion only, no notice')
            return
        await send_notice(context, chat.id, user, 'delete_external_reply_unseen', decision)
        return
    if decision.planned == "delete_quote":
        if cfg.DRY_RUN:
            logger.warning('AI_QUOTE_SIMULATION | update=%s | user=%s | would_delete=1 | '
                           'violation=0 | NO_ACTION', update.update_id, user.id)
        else:
            try:
                await message.delete()
                decision.executed = "delete"
                logger.info('AI_QUOTE_DELETED | update=%s | user=%s | violation=0',
                            update.update_id, user.id)
            except Exception as exc:
                decision.error = type(exc).__name__
                logger.exception('Failed to delete quote-only message %s', message.message_id)
        return
    if decision.planned == "allow":
        logger.info('DIAG_SKIP | instance=%s | update=%s | reason=not_spam',
                    DIAG_INSTANCE, update.update_id)
        return
    next_violations = ((record['newcomer_violations'] if newcomer else
                        active_regular_violations(record, cfg.datetime.now(timezone.utc))) + 1)
    proposed_action = action_for(next_violations, newcomer)
    decision.planned = "delete" if is_admin and not cfg.DRY_RUN else proposed_action
    logger.warning('Spam candidate | user=%s | msg=%s | score=%s | obvious_ad=%s | %s | '
                   'next_violation=%s | newcomer=%s | proposed_action=%s | DRY_RUN=%s',
                   user.id, message.message_id, score, obvious_ad, reasons,
                   next_violations, newcomer, proposed_action, cfg.DRY_RUN)
    if cfg.DRY_RUN:
        # Simulated counters never modify production counters or history.
        simulated_count = await simulate(cfg, pool, chat.id, user.id, newcomer)
        decision.planned = action_for(simulated_count, newcomer)
        logger.warning('SIMULATION | user=%s | simulated_violation=%s | newcomer=%s | '
                       'proposed_action=%s | NO deletion, mute, ban or notice',
                       user.id, simulated_count, newcomer,
                       decision.planned)
        return
    try:
        await message.delete()
        decision.executed = "delete"
    except Exception as exc:
        decision.error = type(exc).__name__
        logger.exception('Could not delete message %s; no penalty recorded', message.message_id)
        return
    if is_admin:
        logger.info('Admin test: deletion only, no penalties or notices')
        return
    violations, locked_newcomer, history_id, sanction = await register(
        cfg, pool, chat.id, user.id, message.message_id, body, decision)
    action = decision.planned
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
                until_date=cfg.datetime.now(timezone.utc) + timedelta(hours=MUTE_HOURS),
                use_independent_chat_permissions=True,
            )
    except Exception as exc:
        decision.error = type(exc).__name__
        logger.exception('Failed to enforce %s | user=%s', action, user.id)
        status = 'failed'
    if status == "success" and sanction:
        decision.executed = action
    if sanction:
        await history.finish(pool, history_id, status)
        if status == 'failed':
            return  # Do not announce a punishment that failed.
    await send_notice(context, chat.id, user, action, decision)
    if action.startswith("delete_and_warn") and decision.notice_sent:
        decision.executed = action
