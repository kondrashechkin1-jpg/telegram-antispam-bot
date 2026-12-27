import unicodedata
from datetime import timedelta, timezone

from config import constants

from .context import extract_links
from .patterns import (
    CONTACT, OFFER, REPORT, SELLER, PRICE, SALES_CALL,
    CTA_RE,
    DM_RE,
    MENTION_RE,
    OLD_PATTERNS,
    PROFILE_DEST_RE,
    PROFILE_LINK_RE,
    PROMO_CONTEXT_RE,
    SALES_RE,
    TG_RE,
)


def assess(message, body, record, clock):
    links = extract_links(message, body)
    tg_link = any(TG_RE.search(link) for link in links)
    has_link = bool(links)
    profile_destination = bool(PROFILE_DEST_RE.search(body))
    profile_cta = bool(PROFILE_LINK_RE.search(body)) or (profile_destination and bool(PROMO_CONTEXT_RE.search(body)))
    cta = bool(CTA_RE.search(body)) or profile_cta
    sales = bool(SALES_RE.search(body))
    dm = bool(DM_RE.search(body))
    old = any(p.search(body) for p in OLD_PATTERNS)
    mentions = bool(MENTION_RE.search(body))
    score = (4 if old else 0) + (2 if has_link else 0) + (2 if tg_link else 0)
    score += (3 if cta else 0) + (2 if profile_cta else 0) + (2 if sales else 0) + (2 if dm else 0)
    joined_at = record['joined_at']
    if joined_at and timedelta(0) <= clock.now(timezone.utc) - joined_at < timedelta(hours=constants.NEWCOMER_HOURS):
        score += 1
    if record['message_count'] == 1 and has_link:
        score += 1
    # This is a heuristic, NOT a definitive determination of advertising.
    obvious_ad = (cta and (has_link or mentions) and (sales or tg_link or has_link)) or (dm and sales and has_link)
    reasons = f'old={old}, link={has_link}, telegram={tg_link}, cta={cta}, profile_cta={profile_cta}, sales={sales}, dm={dm}, mention={mentions}'
    return score, obvious_ad, old, reasons


def fallback(message, body, old, obvious, previous, active):
    """Independent commercial signal plus a destination. Never gates GPT access."""
    text = unicodedata.normalize("NFKC", body).casefold().translate(
        dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff")))
    commercial = bool(OFFER.search(text))
    destination = bool(CONTACT.search(text) or extract_links(message, body) or MENTION_RE.search(text))
    call = bool(SALES_CALL.search(text))
    if REPORT.search(text.replace("не спам", "")):
        return False
    if "?" in text and not SELLER.search(text) and not call:
        return False
    if call and (PRICE.search(text) or SALES_RE.search(text) or
                 (commercial and (destination or SELLER.search(text)))):
        return True
    if commercial and not (SELLER.search(text) or CTA_RE.search(text) or CONTACT.search(text)
                           or SALES_RE.search(text) or DM_RE.search(text)):
        commercial = False
    strong = (old or (commercial and destination) or
              (obvious and (CTA_RE.search(text) or DM_RE.search(text))))
    if active:
        # A bare link, a quote or a weak score must not become a penalty on API failure.
        return bool(strong and (old or commercial or SELLER.search(text)))
    return bool(previous or strong)
