import logging
import re
import time
from datetime import timezone

import httpx

from config import settings
from config.settings import rates
from database import budget
from moderation.context import build_message_context
from services.owner import alert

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
        if not await reserve_request(cfg, pool, month, day, update_id, reserve):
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
        return await validate(app, cfg.AI_MODEL, update_id, data, output, usage, response_schema, context_data)
    except httpx.HTTPStatusError as exc:
        # Log only safe structured fields, never response text, headers, or secrets.
        status = exc.response.status_code
        error_type = 'unknown'
        error_code = 'unknown'
        error_param = 'unknown'
        try:
            api_error = exc.response.json().get('error', {})
            if isinstance(api_error, dict):
                for field, value in [('type', api_error.get('type')), ('code', api_error.get('code')), ('param', api_error.get('param'))]:
                    if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_\-]{1,64}', value):
                        if field == 'type':
                            error_type = value
                        elif field == 'code':
                            error_code = value
                        else:
                            error_param = value
        except (ValueError, AttributeError, TypeError):
            pass
        logger.warning('AI_SHADOW_HTTP_ERROR | update=%s | status=%s | api_type=%s | api_code=%s | api_param=%s | NO_ACTION',
                       update_id, status, error_type, error_code, error_param)
        if status in (400, 401, 403, 404, 429):
            app.bot_data.update(ai_visible=False, ai_check_after=time.monotonic() + settings.AI_RECHECK_INTERVAL)
        await alert(app, cfg.AI_MODEL, f'HTTP {status}')
    except Exception as exc:
        await alert(app, cfg.AI_MODEL, type(exc).__name__)
        # Never log headers, tokens, request body, or response body.
        logger.warning('AI_SHADOW_ERROR | update=%s | type=%s | NO_ACTION',
                       update_id, type(exc).__name__)
