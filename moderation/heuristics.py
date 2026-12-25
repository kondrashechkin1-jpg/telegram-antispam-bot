from datetime import timedelta, timezone

from config import constants

from .context import extract_links
from .patterns import (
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
