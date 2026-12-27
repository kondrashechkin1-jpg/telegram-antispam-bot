import logging
import time
from datetime import timezone

import httpx

from config import settings
from config.settings import rates
from database import budget
from moderation.context import build_message_context
from services.owner import alert, incident

from .availability import available
from .budget import cost_micro, reserve_micro, reserve_request
from .request import build_ai_request
from .response import validate

logger = logging.getLogger(__name__)


async def ai_shadow_check(cfg, message, body, update_id, app, *, client_factory=None):
    # Independent fail-open observer.
    if not (cfg.AI_SHADOW_ENABLED or cfg.AI_MODERATION_ENABLED) or not await available(app, cfg.AI_MODEL, cfg.OPENAI_API_KEY):
        return None
    pool = app.bot_data['db']
    # Serialize budget reservations across concurrent handlers AND deployments via DB.
    day = cfg.datetime.now(timezone.utc).date().isoformat()
    month = day[:7]
    try:
        context_data = build_message_context(message, body)
        request = build_ai_request(context_data, cfg.AI_MODEL)
        response_schema = request['text']['format']['schema']
        prices = rates(cfg.AI_MODEL)
        reserve = reserve_micro(prices, request)
        reserved = await reserve_request(cfg, pool, month, day, update_id, reserve)
        if reserved is False:
            await incident(app, "budget")
        if not reserved:
            return
        async with (client_factory or httpx.AsyncClient)(timeout=settings.AI_REQUEST_TIMEOUT) as client:
            response = await client.post('https://api.openai.com/v1/responses',
                headers={'Authorization': 'Bearer ' + cfg.OPENAI_API_KEY}, json=request)
            response.raise_for_status()
            data = response.json()
        output = ''.join(part.get('text', '') for item in data.get('output', [])
                         for part in item.get('content', []) if part.get('type') == 'output_text')
        usage = data.get('usage') or {}
        inputs, outputs = usage.get('input_tokens'), usage.get('output_tokens')
        if all(type(n) is int and n >= 0 for n in (inputs, outputs)):
            estimate = cost_micro(prices, inputs, outputs)
            await budget.estimate_cost(pool, update_id, estimate)
        result = await validate(app, cfg.AI_MODEL, update_id, data, output, usage, response_schema, context_data)
        if result is None:
            pause(app, 60)
        return result
    except httpx.HTTPStatusError as exc:
        # Log only safe structured fields, never response text, headers, or secrets.
        status = exc.response.status_code
        code = "unknown"
        try:
            value = exc.response.json()["error"]["code"]
            if value in ("model_not_found", "rate_limit_exceeded", "insufficient_quota",
                         "unsupported_parameter", "invalid_api_key"):
                code = value
        except (ValueError, KeyError, TypeError):
            pass
        logger.warning("AI_SHADOW_HTTP_ERROR update=%s status=%s api_code=%s", update_id, status, code)
        delay = settings.AI_RECHECK_INTERVAL if status < 500 else 60
        retry = exc.response.headers.get("retry-after", "")
        if retry.isascii() and retry.isdigit() and len(retry) <= 9:
            delay = max(delay, int(retry))
        pause(app, delay)
        await alert(app, cfg.AI_MODEL, f'HTTP {status}')
    except Exception as exc:
        pause(app, 60)
        await alert(app, cfg.AI_MODEL, type(exc).__name__)
        # Never log headers, tokens, request body, or response body.
        logger.warning('AI_SHADOW_ERROR | update=%s | type=%s | NO_ACTION',
                       update_id, type(exc).__name__)

def pause(app, seconds):
    # A POST may already have been billed. Resume only on a later event.
    app.bot_data.update(ai_visible=False, ai_check_after=time.monotonic() + seconds)
