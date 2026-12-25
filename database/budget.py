from config import constants


async def lock_usage(conn, month, day):
    await conn.execute('SELECT pg_advisory_xact_lock($1)', constants.AI_BUDGET_LOCK_ID)
    monthly = await conn.fetchval('''SELECT COUNT(*) FROM ai_request_budget
                    WHERE month=$1''', month)
    daily = await conn.fetchval('''SELECT COUNT(*) FROM ai_request_budget
                    WHERE day=$1''', day)
    reserved = await conn.fetchval('''SELECT COALESCE(SUM(reserved_micro), 0)
                    FROM ai_request_budget WHERE month=$1''', month)
    return monthly, daily, reserved


async def insert(conn, month, day, update_id, model, reserve):
    return await conn.fetchval('''INSERT INTO ai_request_budget
                    (month, day, update_id, model, reserved_micro) VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (update_id) DO NOTHING RETURNING update_id''', month, day, update_id, model, reserve)


async def estimate_cost(pool, update_id, estimate):
    async with pool.acquire() as conn:
        await conn.execute('''UPDATE ai_request_budget SET estimated_micro=$2,
                    reserved_micro=CASE WHEN reserved_micro<$2 THEN $2 ELSE reserved_micro END
                    WHERE update_id=$1''', update_id, estimate)
