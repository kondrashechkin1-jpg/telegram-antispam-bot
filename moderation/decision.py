import logging
from dataclasses import dataclass

from ai.client import ai_shadow_check
from config import constants
from services.diagnostics import DIAG_INSTANCE

from .context import build_message_context
from .heuristics import assess, fallback
from .policy import effective_newcomer

logger = logging.getLogger(__name__)


@dataclass
class Decision:
    source: str
    reason: str
    confidence: float | None
    newcomer: bool
    score: int
    obvious_ad: bool
    planned: str
    executed: str = "none"
    error: str | None = None
    notice_sent: bool = False


async def decide(cfg, update, context, body, record):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    score, obvious_ad, old, reasons = assess(message, body, record, cfg.datetime)
    suspicious = old or score >= constants.SPAM_SCORE_THRESHOLD or obvious_ad
    newcomer = effective_newcomer(cfg, record, chat.id, user.id)
    message_context = build_message_context(message, body)
    external_unseen = (message_context['has_external_reply']
                       and not bool(message_context['visible_quote']))
    # Telegram can show an external-reply preview to users without exposing its
    # text to the Bot API. For regular members, remove such messages without a
    # violation and explain why. Newcomers keep the normal violation ladder.
    if external_unseen and not newcomer:
        logger.info('DIAG_DECISION | instance=%s | update=%s | score=%s | suspicious=%s | '
                    'quote_only=False | source=external_reply_guard | '
                    'external_reply_unseen=True | regular_no_violation=True',
                    DIAG_INSTANCE, update.update_id, score, False)
        return Decision("external_reply_guard", "external_reply_unseen=True", None,
                        newcomer, score, obvious_ad, "delete_external_reply_unseen")

    # Single AI call. When AI is enabled for moderation, use its verdict
    # instead of independently applying the heuristic to the same message.
    ai_result = None
    ai_context = None
    quote_only = False
    source = 'heuristic'
    if external_unseen and newcomer:
        # The hidden external content cannot be inspected, so newcomers are
        # handled by the standard first/second-violation policy without AI.
        suspicious = True
        source = 'external_reply_guard'
        reasons = 'external_reply_unseen=True; newcomer_policy=standard_violation'
    else:
        if cfg.AI_MODERATION_ENABLED and cfg.OPENAI_API_KEY:
            ai_verdict = await ai_shadow_check(cfg, message, body, update.update_id, context.application)
            if ai_verdict:
                ai_result, ai_context = ai_verdict
        elif cfg.AI_SHADOW_ENABLED and cfg.OPENAI_API_KEY:
            context.application.create_task(
                ai_shadow_check(cfg, message, body, update.update_id, context.application),
                update=update)
        if ai_result is not None and ai_result["confidence"] < constants.AI_VIOLATION_MIN:
            logger.info("AI_UNCERTAIN update=%s", update.update_id)
            ai_result = None
        if ai_result is None:
            suspicious = fallback(message, body, old, obvious_ad, suspicious, cfg.AI_MODERATION_ENABLED)
        else:
            source = 'ai'
            suspicious, quote_only = interpret_ai(ai_result, ai_context, update.update_id)
            reasons = ('ai: ' + ai_result['reason'])[:constants.HISTORY_REASON_CHARS]
    logger.info('DIAG_DECISION | instance=%s | update=%s | score=%s | suspicious=%s | '
                'quote_only=%s | source=%s',
                DIAG_INSTANCE, update.update_id, score, suspicious, quote_only, source)
    plan = "delete_quote" if quote_only else "violation" if suspicious else "allow"
    return Decision(source, reasons, ai_result['confidence'] if ai_result is not None else None,
                    newcomer, score, obvious_ad, plan)


def interpret_ai(ai_result, ai_context, update_id):
    # Forwarded advertising is published message content.
    # An ordinary reply preview alone is NOT a visible advertising quote.
    # For the user's own text, require both a spam classification and
    # promotional intent. This prevents contradictory model outputs such as
    # message_spam=True + intentional_promotion=False from deleting normal
    # complaints or discussions about spam.
    own_spam = (ai_result['message_spam']
                and ai_result['intentional_promotion'])
    visible_quote = bool(ai_context['visible_quote'])
    quote_spam = visible_quote and ai_result['quoted_spam']
    # Intent is the decisive guard for a visible quote. This deliberately
    # survives a contradictory quoted_spam=False result when the model has
    # already concluded that the author is intentionally promoting it.
    promoted_quote = visible_quote and ai_result['intentional_promotion']
    suspicious = own_spam or promoted_quote
    # A visible advertising quote used for criticism/reporting is removed
    # from the chat, but does not count as a violation.
    quote_only = quote_spam and not own_spam and not ai_result['intentional_promotion']
    if ai_result['message_spam'] and not ai_result['intentional_promotion']:
        logger.warning('AI_MESSAGE_INCONSISTENT | update=%s | message_spam=True | '
                       'intentional_promotion=False | treating_own_text_as_spam=False',
                       update_id)
    if visible_quote and ai_result['intentional_promotion'] and not ai_result['quoted_spam']:
        logger.warning('AI_QUOTE_INCONSISTENT | update=%s | quoted_spam=False | '
                       'intentional_promotion=True | treating_as_promoted_quote=True',
                       update_id)
    return suspicious, quote_only
