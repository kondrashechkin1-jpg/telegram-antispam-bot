import logging

logger = logging.getLogger(__name__)


async def save_join(chat_id, user_id, joined_at, pool):
    async with pool.acquire() as conn:
        await conn.execute('''
            INSERT INTO group_members (chat_id, user_id, joined_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (chat_id, user_id) DO UPDATE SET
                joined_at=EXCLUDED.joined_at
            WHERE group_members.joined_at IS NULL OR group_members.joined_at < EXCLUDED.joined_at
        ''', chat_id, user_id, joined_at)
    logger.info('Member joined')


async def claim_message(pool, chat_id, user_id, update_id, job):
    async with pool.acquire() as conn, conn.transaction():
        # Claim once before any external side effect. A new edit has a new update_id.
        claimed = await conn.fetchval("""
                INSERT INTO moderation_updates (chat_id, update_id) VALUES ($1, $2)
                ON CONFLICT (chat_id, update_id) DO NOTHING RETURNING update_id
            """, chat_id, update_id)
        if claimed is None:
            logger.info('DIAG_SKIP | update=%s | reason=duplicate', update_id)
            return
        row = await conn.fetchrow('''
                INSERT INTO group_members (chat_id, user_id, last_message_at, message_count)
                VALUES ($1, $2, NOW(), 1)
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                    last_message_at=NOW(), message_count=group_members.message_count+1
                RETURNING joined_at, message_count, violations, newcomer_violations, last_violation_at, first_violation_newcomer
            ''', chat_id, user_id)
        job.data['record'] = {k: v.isoformat() if hasattr(v, "isoformat") else v
                              for k, v in dict(row).items()}
        await job.save("analyze", conn)
        return row
