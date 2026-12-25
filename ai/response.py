import json
import logging
import re

from services.owner import alert

logger = logging.getLogger(__name__)


async def validate(app, model, update_id, data, output, usage, response_schema, context_data):
    if data.get('status', 'completed') != 'completed':
        await alert(app, model, 'незавершённый ответ')
        return
    logger.info('AI_SHADOW_RESPONSE | update=%s | response_status=%s | output_items=%s | text_chars=%s | output_tokens=%s | NO_ACTION',
                update_id, data.get('status', 'unknown'), len(data.get('output') or []),
                len(output), usage.get('output_tokens'))
    if not output.strip():
        logger.warning('AI_SHADOW_EMPTY | update=%s | response_status=%s | incomplete_reason=%s | NO_ACTION',
                       update_id, data.get('status', 'unknown'),
                       (data.get('incomplete_details') or {}).get('reason', 'unknown'))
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
    logger.info('AI_QUOTE_SHADOW | update=%s | message_spam=%s | quoted_spam=%s | '
                'intentional_promotion=%s | visible_quote=%s | external_reply=%s | '
                'forwarded=%s | confidence=%s | reason=%s | input_tokens=%s | '
                'output_tokens=%s | NO_ACTION',
                update_id, result['message_spam'], result['quoted_spam'],
                result['intentional_promotion'], bool(context_data['visible_quote']),
                context_data['has_external_reply'], context_data['is_forwarded'],
                result['confidence'], result['reason'][:140],
                usage.get('input_tokens'), usage.get('output_tokens'))
    return result, context_data
