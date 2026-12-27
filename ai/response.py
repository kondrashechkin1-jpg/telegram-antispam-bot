import json
import logging
import re

from services.owner import alert

logger = logging.getLogger(__name__)


async def validate(app, model, update_id, data, output, usage, response_schema, context_data):
    if data.get('status', 'completed') != 'completed':
        await alert(app, model, 'незавершённый ответ')
        return
    if not output.strip():
        logger.warning("AI_SHADOW_EMPTY update=%s", update_id)
        await alert(app, model, 'ошибка формата ответа')
        return
    cleaned = output.strip()
    if cleaned.startswith('```'):
        cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', cleaned, flags=re.I).strip()
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        logger.warning('AI_SHADOW_JSON_INVALID | update=%s | text_chars=%s | response_status=%s | NO_ACTION',
                       update_id, len(output), data.get('status', 'unknown'))
        await alert(app, model, 'ошибка формата ответа')
        return
    if (not isinstance(result, dict)
        or set(result) != set(response_schema['required'])
        or any(not isinstance(result.get(k), bool) for k in
               ('message_spam', 'quoted_spam', 'intentional_promotion'))
        or isinstance(result.get('confidence'), bool)
        or not isinstance(result.get('confidence'), (int, float))
        or not 0 <= result['confidence'] <= 1
        or not isinstance(result.get('reason'), str)):
        logger.warning('AI_SHADOW_SCHEMA_INVALID | update=%s | NO_ACTION', update_id)
        await alert(app, model, 'ошибка формата ответа')
        return
    # The caller decides whether to moderate. No action occurs inside this function.
    logger.info("AI_VERDICT update=%s confidence=%.2f", update_id, result["confidence"])
    return result, context_data
