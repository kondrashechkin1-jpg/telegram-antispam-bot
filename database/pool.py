import asyncpg

from config import constants


async def connect(app, url, migrate):
    pool = await asyncpg.create_pool(
        url, min_size=constants.DB_POOL_MIN_SIZE, max_size=constants.DB_POOL_MAX_SIZE,
        timeout=10, command_timeout=65
    )
    app.bot_data['db'] = pool
    try:
        async with pool.acquire() as conn:
            await migrate(conn)
    except BaseException:
        await pool.close()
        raise


async def close(app):
    pool = app.bot_data.get('db')
    if pool:
        await pool.close()
