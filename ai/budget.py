import json
import logging
from decimal import ROUND_CEILING

from config import constants, settings
from database import budget

logger = logging.getLogger(__name__)


def cost_micro(prices, inputs, outputs):
    return int((prices[0] * inputs + prices[1] * outputs).to_integral_value(rounding=ROUND_CEILING))


def reserve_micro(prices, request):
    # UTF-8 byte count plus framing margin, not a provider-side billing guarantee.
    size = len(json.dumps(request, ensure_ascii=False).encode("utf-8")) + constants.AI_RESERVE_FRAMING_BYTES
    return max(settings.AI_MIN_RESERVE_MICRO, cost_micro(prices, size, request["max_output_tokens"]))


async def reserve_request(cfg, pool, month, day, update_id, reserve):
    async with pool.acquire() as conn:
        async with conn.transaction():
            monthly, daily, reserved = await budget.lock_usage(conn, month, day)
            if (monthly >= cfg.AI_MAX_REQUESTS_MONTH or daily >= cfg.AI_MAX_REQUESTS_DAY
                or reserved + reserve > round(cfg.AI_MONTHLY_RESERVED_USD_LIMIT * constants.MICRO_USD_PER_USD)):
                logger.warning('AI_BUDGET_STOP | month=%s | day=%s | month_calls=%s | day_calls=%s',
                               month, day, monthly, daily)
                return False
            inserted = await budget.insert(conn, month, day, update_id, cfg.AI_MODEL, reserve)
            if inserted is None:
                logger.info('AI_DUPLICATE_SKIP | update=%s | NO_ACTION', update_id)
                return
    return True
