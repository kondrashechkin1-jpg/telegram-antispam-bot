import asyncio
import logging

from config import constants
from database import history

logger = logging.getLogger(__name__)


async def cleanup_history_loop(app):
    # Delete detailed evidence after 30 days; never touch member counters.
    while True:
        try:
            result = await history.cleanup(app.bot_data['db'])
            logger.info('HISTORY_CLEANUP | %s', result)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('History cleanup failed')
        await asyncio.sleep(constants.CLEANUP_INTERVAL_SECONDS)
