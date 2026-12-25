import asyncio
import time

import httpx

from config import constants, settings
from config.settings import rates
from services.owner import alert


async def available(app, model, key):
    """Check model visibility without generating tokens. Recheck failures in 5 min."""
    if not key:
        await alert(app, model, "нет ключа API")
        return False
    if model not in (constants.NANO_MODEL, constants.LUNA_MODEL):
        await alert(app, "unknown", "неподдерживаемое имя модели")
        return False
    lock = app.bot_data.setdefault("ai_probe_lock", asyncio.Lock())
    async with lock:
        return await _probe(app, model, key)


async def _probe(app, model, key):
    if app.bot_data.get("ai_checked_model") == model:
        if time.monotonic() < app.bot_data.get("ai_check_after", 0):
            return app.bot_data.get("ai_visible", False)
    app.bot_data.update(ai_checked_model=model, ai_visible=False,
                        ai_check_after=time.monotonic() + settings.AI_RECHECK_INTERVAL)
    try:
        async with httpx.AsyncClient(timeout=settings.AI_PROBE_TIMEOUT) as client:
            response = await client.get("https://api.openai.com/v1/models/" + model,
                                        headers={"Authorization": "Bearer " + key})
            response.raise_for_status()
            if response.json().get("id") != model:
                raise ValueError("Unexpected model")
    except Exception as exc:
        reason = (f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError)
                  else type(exc).__name__)
        await alert(app, model, reason)
        return False
    if not rates(model):
        await alert(app, model, "не заданы корректные тарифы")
        return False
    app.bot_data.update(ai_visible=True, ai_check_after=time.monotonic() + settings.AI_PROBE_TTL)
    return True
