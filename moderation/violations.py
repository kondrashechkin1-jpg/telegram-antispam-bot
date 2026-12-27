from dataclasses import asdict
from datetime import timedelta, timezone

from config.constants import MUTE_HOURS
from database import history, simulation

from .policy import confirmed_action, active_regular_violations, effective_newcomer


async def simulate(cfg, pool, chat_id, user_id, decision, job):
    newcomer = decision.newcomer
    async with pool.acquire() as conn:
        async with conn.transaction():
            sim = await simulation.lock(conn, chat_id, user_id)
            now = cfg.datetime.now(timezone.utc)
            simulated_count = ((sim['newcomer_violations'] if newcomer else
                                active_regular_violations(sim, now)) + 1)
            decision.planned = confirmed_action(simulated_count, newcomer, decision)
            if decision.planned != "delete_only_uncertain":
                await simulation.increment(conn, chat_id, user_id, newcomer, simulated_count, now)
            await job.save("done", conn)
    return simulated_count


async def register(cfg, pool, chat_id, user_id, message_id, body, decision, job):
    # Atomic counters and audit record. Only record confirmed deletions.
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await history.lock_member(conn, chat_id, user_id)
            locked_newcomer = effective_newcomer(cfg, row, chat_id, user_id)
            now = cfg.datetime.now(timezone.utc)
            violations = ((row['newcomer_violations'] if locked_newcomer else
                           active_regular_violations(row, now)) + 1)
            action = confirmed_action(violations, locked_newcomer, decision)
            if action == "delete_only_uncertain":
                # Removal already succeeded. Do not accumulate an uncertain strike.
                decision.planned = "delete_only_uncertain"
                await job.save("done", conn)
                return
            await history.increment(conn, chat_id, user_id, locked_newcomer, violations, now)
            expires_at = (now + timedelta(hours=MUTE_HOURS)
                          if action == 'delete_and_mute' else None)
            sanction = action in ('delete_and_ban', 'delete_and_mute')
            history_id = await history.record(
                conn, chat_id, user_id, message_id, body, decision.reason, decision.source, action,
                now, expires_at, sanction, decision.confidence)
            decision.planned = action
            job.data.update(history_id=history_id, decision=asdict(decision),
                            expires=expires_at.isoformat() if expires_at else None)
            await job.save("sanction" if sanction else "notice", conn)
