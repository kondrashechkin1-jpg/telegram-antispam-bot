import logging
import time

from config import settings

logger = logging.getLogger(__name__)


async def alert(app, model, reason):
    now = time.monotonic()
    if now < app.bot_data.get("ai_alert_after", 0):
        return
    app.bot_data["ai_alert_after"] = now + settings.AI_ALERT_INTERVAL
    logger.warning("AI_UNAVAILABLE model=%s reason=%s", model, reason)
    owner = settings.owner_chat_id()
    if not owner.isascii() or len(owner) > 19 or not owner.isdigit() or not 0 < int(owner) < 2**63:
        logger.warning("OPENAI_OWNER_CHAT_ID missing or invalid")
        return
    try:
        await app.bot.send_message(int(owner), f"OpenAI ({model}): {reason}. "
                                   "Проверьте доступ и настройки. Действует локальный фильтр.")
    except Exception as exc:
        logger.warning("AI_ALERT_FAILED type=%s", type(exc).__name__)
