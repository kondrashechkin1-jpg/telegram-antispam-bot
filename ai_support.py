"""Model discovery and conservative budgeting. Money is stored in micro-USD."""
import asyncio
import json
import os
import time
import logging
from decimal import Decimal, InvalidOperation, ROUND_CEILING

import httpx

logger = logging.getLogger(__name__)


def selected_model():
    return os.getenv("OPENAI_MODEL", "").strip() or "gpt-5-nano"


def rates(model):
    # Never apply the nano estimate to another model.
    if model == "gpt-5-nano":
        prefix, defaults = "OPENAI_NANO_", ("0.05", "0.40")
    elif model == "gpt-6-luna":
        prefix, defaults = "OPENAI_LUNA_", ("", "")
    else:
        return None
    try:
        values = tuple(Decimal(os.getenv(prefix + side + "_USD_PER_MILLION", default))
                       for side, default in zip(("INPUT", "OUTPUT"), defaults))
        if all(v.is_finite() and 0 < v <= 100000 for v in values):
            return values
    except InvalidOperation:
        pass
    return None


def cost_micro(prices, inputs, outputs):
    return int((prices[0] * inputs + prices[1] * outputs).to_integral_value(rounding=ROUND_CEILING))


def reserve_micro(prices, request):
    # UTF-8 byte count plus framing margin, not a provider-side billing guarantee.
    size = len(json.dumps(request, ensure_ascii=False).encode("utf-8")) + 512
    return max(5000, cost_micro(prices, size, request["max_output_tokens"]))


async def alert(app, model, reason):
    now = time.monotonic()
    if now < app.bot_data.get("ai_alert_after", 0):
        return
    app.bot_data["ai_alert_after"] = now + 900
    logger.warning("AI_UNAVAILABLE model=%s reason=%s", model, reason)
    owner = os.getenv("OPENAI_OWNER_CHAT_ID", "").strip()
    if not owner.isascii() or len(owner) > 19 or not owner.isdigit() or not 0 < int(owner) < 2**63:
        logger.warning("OPENAI_OWNER_CHAT_ID missing or invalid")
        return
    try:
        await app.bot.send_message(int(owner), f"OpenAI ({model}): {reason}. "
                                   "Проверьте доступ и настройки. Действует локальный фильтр.")
    except Exception as exc:
        logger.warning("AI_ALERT_FAILED type=%s", type(exc).__name__)


async def available(app, model, key):
    """Check model visibility without generating tokens. Recheck failures in 5 min."""
    if not key:
        await alert(app, model, "нет ключа API")
        return False
    if model not in ("gpt-5-nano", "gpt-6-luna"):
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
                        ai_check_after=time.monotonic() + 300)
    try:
        async with httpx.AsyncClient(timeout=5) as client:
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
    app.bot_data.update(ai_visible=True, ai_check_after=time.monotonic() + 3600)
    return True
