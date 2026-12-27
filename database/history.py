import time
from config import constants


async def lock_member(conn, chat_id, user_id):
    return await conn.fetchrow('''
                    SELECT violations, newcomer_violations, joined_at, last_violation_at
                    FROM group_members WHERE chat_id=$1 AND user_id=$2 FOR UPDATE
                ''', chat_id, user_id)


async def increment(conn, chat_id, user_id, locked_newcomer, violations, now):
    if locked_newcomer:
        await conn.execute('''UPDATE group_members SET
                        newcomer_violations=$3, total_violations=total_violations+1,
                        last_violation_at=$4 WHERE chat_id=$1 AND user_id=$2''',
            chat_id, user_id, violations, now)
    else:
        await conn.execute('''UPDATE group_members SET
                        violations=$3, total_violations=total_violations+1,
                        last_violation_at=$4 WHERE chat_id=$1 AND user_id=$2''',
            chat_id, user_id, violations, now)


async def record(conn, chat_id, user_id, message_id, body, reasons, source, action,
                 now, expires_at, sanction, confidence):
    return await conn.fetchval('''INSERT INTO moderation_history
                    (chat_id, user_id, message_id, message_text, reason,
                     violation_type, decision_source, action, occurred_at, expires_at, execution_status, ai_confidence)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) RETURNING id''',
        chat_id, user_id, message_id, body[:constants.HISTORY_TEXT_CHARS], reasons,
        'advertising_suspected', source, action, now, expires_at,
        'pending' if sanction else None,
        confidence)


async def set_status(conn, history_id, status):
    await conn.execute('''UPDATE moderation_history
                    SET execution_status=$2 WHERE id=$1''', history_id, status)


async def cleanup(pool):
    async with pool.acquire() as conn:
        result = await conn.execute('''DELETE FROM moderation_history
                    WHERE occurred_at < NOW() - ($1 * INTERVAL '1 day')''',
            constants.HISTORY_RETENTION_DAYS)
        await conn.execute('''DELETE FROM moderation_updates
                    WHERE processed_at < NOW() - ($1 * INTERVAL '1 day')''',
            constants.HISTORY_RETENTION_DAYS)
        await conn.execute("""DELETE FROM moderation_jobs WHERE stage IN ('done','review')
            AND created < $1""", time.time() - constants.HISTORY_RETENTION_DAYS * 86400)
    return result
