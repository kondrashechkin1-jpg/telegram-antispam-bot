from config import constants
from config.constants import AI_MAX_BODY_CHARS

from .patterns import URL_RE


def extract_links(message, body):
    links = URL_RE.findall(body)
    for entity in list(message.entities or ()) + list(message.caption_entities or ()):
        if entity.type == 'text_link' and entity.url:
            links.append(entity.url)
    return links


def build_message_context(message, body):
    """Extract displayed Telegram content without treating reply previews as quotes.

    A normal reply shows a preview in the Telegram client, but Bot API does not
    guarantee which portion is visible. We therefore only mark explicit TextQuote
    objects as confirmed visible quoted text.
    """
    if hasattr(message, 'saved_context'):
        return message.saved_context
    reply = getattr(message, 'reply_to_message', None)
    external = getattr(message, 'external_reply', None)
    quote = getattr(message, 'quote', None)
    external_quote = getattr(external, 'quote', None) if external else None

    def safe_text(obj, limit):
        return (getattr(obj, 'text', None) or getattr(obj, 'caption', None) or '')[:limit] if obj else ''

    local_quote = safe_text(quote, constants.AI_QUOTE_CHARS)
    remote_quote = safe_text(external_quote, constants.AI_QUOTE_CHARS)
    # Some Telegram API versions expose an external reply quote only as a top-level quote.
    displayed_quote = local_quote or remote_quote
    reply_preview = safe_text(reply, constants.AI_PREVIEW_CHARS)
    external_preview = safe_text(external, constants.AI_PREVIEW_CHARS)
    forward_origin = getattr(message, 'forward_origin', None)
    forward_type = type(forward_origin).__name__ if forward_origin else 'none'
    return {
        'message': body[:AI_MAX_BODY_CHARS],
        'links': extract_links(message, body)[:constants.AI_MAX_LINKS],
        'visible_quote': displayed_quote,
        'reply_preview': reply_preview,
        'external_reply_preview': external_preview,
        'has_selected_quote': bool(quote or external_quote),
        'has_external_reply': bool(external),
        'is_forwarded': bool(forward_origin),
        'forward_origin_type': forward_type,
    }
