"""Checkpoint intent before Telegram writes. Only explicit refusals and one timeout on the same deletion are retryable."""
import logging
from dataclasses import asdict

from telegram import ChatPermissions
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from database import history, jobs
from services.admin_cache import ADMIN_IDS_KEY
from services.notices import notice_for, send_notice
from services.owner import incident
from .violations import register, simulate

logger = logging.getLogger(__name__)
IN_FLIGHT = {"deleting", "sanctioning", "notifying"}


async def finish_sanction(job, status, stage):
    async with job.pool.acquire() as conn, conn.transaction():
        await history.set_status(conn, job.data['history_id'], status)
        await job.save(stage, conn)


async def review(job, app):
    logger.warning("REVIEW update=%s stage=%s", job.uid, job.stage)
    if job.stage in ("sanctioning", "sanction"):
        await finish_sanction(job, "unknown" if job.stage == "sanctioning" else "failed", "review")
    else:
        await job.save("review")
    await incident(app, "review")


async def write(job, app, decision, stage, operation):
    previous = job.stage
    await job.save(stage)
    try:
        await operation()
        if stage == "deleting" and job.data.get("delete_timeout_retried"):
            decision.error = None
        return True
    except Exception as exc:
        decision.error = type(exc).__name__
        logger.error("TELEGRAM_WRITE update=%s stage=%s error=%s", job.uid, stage, decision.error,
                     exc_info=(RuntimeError, RuntimeError(decision.error), None))
        job.data["decision"] = asdict(decision)
        if (stage == "deleting" and isinstance(exc, TimedOut)
                and job.attempts < 6 and not job.data.get("delete_timeout_retried")):
            # Repeating deletion of the same chat/message cannot duplicate a
            # sanction. Recheck roles and newer edits on recovery. An ambiguous
            # or not-found retry still requires manual review.
            job.data["delete_timeout_retried"] = True
            logger.warning("DELETE_RETRY update=%s", job.uid)
            await job.save(previous, delay=5)
            await incident(app, "telegram")
        elif isinstance(exc, RetryAfter) and job.attempts < 5:
            seconds = exc.retry_after
            if hasattr(seconds, "total_seconds"):
                seconds = seconds.total_seconds()
            await job.save(previous, delay=max(1, seconds) + 1)
            await incident(app, "telegram")
        elif isinstance(exc, (Forbidden, BadRequest, RetryAfter)):
            if stage == "sanctioning":
                await finish_sanction(job, "failed", "review")
            else:
                await job.save("review")
            await incident(app, "rights" if not isinstance(exc, RetryAfter) else "telegram")
        else:
            await review(job, app)
        return False


async def execute(cfg, update, context, is_admin, decision, job):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    app = context.application
    if decision.planned == "allow":
        return await job.save("done")
    if cfg.DRY_RUN:
        if decision.planned == "violation":
            count = await simulate(cfg, job.pool, chat.id, user.id, decision, job)
            logger.info("SIMULATION count=%s newcomer=%s planned=%s", count, decision.newcomer, decision.planned)
        else:
            await job.save("done")
        return
    # A role change may arrive while GPT or a database lock is pending.
    if user.id in (app.bot_data.get(ADMIN_IDS_KEY) or ()) and not is_admin:
        return await review(job, app)
    if job.stage == "ready":
        if await jobs.superseded(job):
            return await review(job, app)
        if not await write(job, app, decision, "deleting", lambda: message.delete(read_timeout=15.0)):
            return
        decision.executed = "delete"
        job.data["decision"] = asdict(decision)
        if is_admin or decision.planned == "delete_quote":
            return await job.save("done")
        await job.save("notice" if decision.planned == "delete_external_reply_unseen" else "deleted")
    if job.stage == "deleted":
        await register(cfg, job.pool, chat.id, user.id, message.message_id,
                       job.data["body"], decision, job)
    action = decision.planned
    if job.stage == "sanction":
        if user.id in (app.bot_data.get(ADMIN_IDS_KEY) or ()):
            return await review(job, app)
        async def sanction():
            if action == "delete_and_ban":
                await context.bot.ban_chat_member(chat.id, user.id, revoke_messages=False)
            else:
                await context.bot.restrict_chat_member(
                    chat.id, user.id, permissions=ChatPermissions(can_send_messages=False),
                    until_date=cfg.datetime.fromisoformat(job.data["expires"]),
                    use_independent_chat_permissions=True)
        if not await write(job, app, decision, "sanctioning", sanction):
            return
        decision.executed = action
        job.data["decision"] = asdict(decision)
        await finish_sanction(job, "success", "notice")
    if job.stage == "notice":
        if notice_for(action, ""):
            sent = await write(job, app, decision, "notifying",
                               lambda: send_notice(context, chat.id, user, action, decision))
            if not sent:
                return
            if action.startswith("delete_and_warn"):
                decision.executed = action
        await job.save("done")
