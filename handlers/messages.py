"""Process live events and resume expired leases through the same state machine."""
import asyncio
import logging
import time
from dataclasses import asdict
from datetime import datetime, timezone
from types import SimpleNamespace

from database import jobs, members
from moderation.decision import Decision, decide
from moderation.enforcement import IN_FLIGHT, execute, review
from moderation.policy import action_for, active_regular_violations
from services import admin_cache, inbox
from services.owner import incident

logger = logging.getLogger(__name__)


async def check_message(cfg, update, context):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if (not message or not chat or not user or user.is_bot or chat.id != cfg.ALLOWED_CHAT_ID
            or not (message.text or message.caption)):
        return
    pool = context.application.bot_data["db"]
    try:
        if not isinstance(getattr(context.application, "update_queue", None), inbox.Inbox):
            await inbox.persist(cfg, pool, update)
        job = await jobs.acquire(pool, chat.id, update.update_id, cfg.DRY_RUN)
    except Exception as exc:
        logger.error("INBOX_FAILURE type=%s", type(exc).__name__)
        await incident(context.application, "storage")
        return
    if job:
        return await process(cfg, update, context, job)


async def process(cfg, update, context, job):
    app = context.application
    decision = None
    try:
        logger.info("MODERATION update=%s stage=%s attempt=%s", job.uid, job.stage, job.attempts)
        if job.stage in IN_FLIGHT or job.attempts > 6 or time.time() - job.created > 3600:
            return await review(job, app)
        try:
            admin = await admin_cache.is_admin(update, context)
        except Exception as exc:
            logger.error("ADMIN_CHECK_FAILED type=%s", type(exc).__name__,
                         exc_info=(RuntimeError, RuntimeError(type(exc).__name__), None))
            await job.save(job.stage, delay=min(300, 2 ** job.attempts))
            await incident(app, "telegram")
            return
        if admin and (not cfg.TEST_ADMINS or job.stage in ("deleted", "notice", "sanction")):
            if job.stage == "queued":
                return await job.save("done")
            return await review(job, app)
        if job.stage == "queued":
            record = await members.claim_message(job.pool, job.chat, job.data["user"], job.uid, job)
            if record is None:  # A legacy update predating the inbox.
                return await job.save("done")
        if job.stage == "analyze":
            record = {k: datetime.fromisoformat(v) if k.endswith("_at") and v else v
                      for k, v in job.data["record"].items()}
            decision = await decide(cfg, update, context, job.data["body"], record)
            if decision.planned == "violation" and not cfg.DRY_RUN:
                count = (record["newcomer_violations"] if decision.newcomer else
                         active_regular_violations(record, cfg.datetime.now(timezone.utc)))
                decision.planned = "delete" if admin else action_for(count + 1, decision.newcomer)
            job.data["decision"] = asdict(decision)
            await job.save("ready")
        else:
            decision = Decision(**job.data["decision"])
        await execute(cfg, update, context, admin, decision, job)
        logger.info("MODERATION_RESULT update=%s stage=%s plan=%s executed=%s",
                    job.uid, job.stage, decision.planned, decision.executed)
    except Exception as exc:
        # Never overwrite a possibly committed checkpoint with stale in-memory state.
        # The next worker reads the durable phase after the lease expires.
        if decision:
            decision.error = type(exc).__name__
        logger.error("MODERATION_INTERRUPTED update=%s stage=%s type=%s",
                     job.uid, job.stage, type(exc).__name__)
        await incident(app, "storage")
    return decision


async def recover(cfg, app):
    pool = app.bot_data["db"]
    for row in await jobs.due(pool, cfg.ALLOWED_CHAT_ID, cfg.DRY_RUN):
        job = await jobs.acquire(pool, cfg.ALLOWED_CHAT_ID, row["update_id"], cfg.DRY_RUN)
        if job:
            context = SimpleNamespace(bot=app.bot, application=app)
            await process(cfg, inbox.restore(job, app.bot), context, job)


async def recovery_loop(cfg, app):
    while True:
        await asyncio.sleep(10)
        try:
            await recover(cfg, app)
        except Exception as exc:
            logger.error("RECOVERY_FAILURE type=%s", type(exc).__name__)
            await incident(app, "storage")
