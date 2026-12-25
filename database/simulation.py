async def lock(conn, chat_id, user_id):
    sim = await conn.fetchrow('''
                        INSERT INTO moderation_simulation (chat_id, user_id)
                        VALUES ($1, $2)
                        ON CONFLICT (chat_id, user_id) DO NOTHING
                        RETURNING violations, newcomer_violations, last_violation_at
                    ''', chat_id, user_id)
    if sim is None:
        sim = await conn.fetchrow('''SELECT violations, newcomer_violations,
                            last_violation_at FROM moderation_simulation
                            WHERE chat_id=$1 AND user_id=$2 FOR UPDATE''', chat_id, user_id)
    return sim


async def increment(conn, chat_id, user_id, newcomer, simulated_count, now):
    if newcomer:
        await conn.execute('''UPDATE moderation_simulation
                            SET newcomer_violations=$3, last_violation_at=$4
                            WHERE chat_id=$1 AND user_id=$2''', chat_id, user_id,
            simulated_count, now)
    else:
        await conn.execute('''UPDATE moderation_simulation
                            SET violations=$3, last_violation_at=$4
                            WHERE chat_id=$1 AND user_id=$2''', chat_id, user_id,
            simulated_count, now)
