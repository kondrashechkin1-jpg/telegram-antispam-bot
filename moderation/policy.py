from datetime import timedelta, timezone

from config.constants import NEWCOMER_HOURS, VIOLATION_RESET_DAYS


def force_regular_for(cfg, chat_id, user_id):
    return (cfg.TEST_FORCE_REGULAR and cfg.TEST_FORCE_REGULAR_USER_ID > 0
            and cfg.TEST_FORCE_REGULAR_CHAT_ID < 0
            and chat_id == cfg.TEST_FORCE_REGULAR_CHAT_ID == cfg.ALLOWED_CHAT_ID
            and user_id == cfg.TEST_FORCE_REGULAR_USER_ID)


def effective_newcomer(cfg, record, chat_id, user_id):
    # Status depends ONLY on current membership age, never on first violation.
    return not force_regular_for(cfg, chat_id, user_id) and newcomer_on_first_violation(cfg, record)


def newcomer_on_first_violation(cfg, record):
    joined_at = record['joined_at']
    if joined_at is None:
        return False  # Unknown join date: safer long-term-member rules.
    age = cfg.datetime.now(timezone.utc) - joined_at
    return timedelta(0) <= age < timedelta(hours=NEWCOMER_HOURS)


def active_regular_violations(record, now):
    last = record['last_violation_at']
    if last is None or now - last >= timedelta(days=VIOLATION_RESET_DAYS):
        return 0
    return record['violations']


def action_for(violations, newcomer):
    if newcomer:
        return 'delete_and_ban' if violations >= 2 else 'delete_only_new'
    if violations == 1:
        return 'delete_and_warn_regular_first'
    if violations == 2:
        return 'delete_and_warn_regular'
    return 'delete_and_mute'
