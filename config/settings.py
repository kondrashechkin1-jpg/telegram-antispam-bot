"""Load the bot snapshot at bot import. Other readers intentionally run on demand."""
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .constants import LUNA_MODEL, NANO_MODEL

# Fixed limits, not additional environment overrides.
AI_MAX_REQUESTS_MONTH = 900
AI_MAX_REQUESTS_DAY = 100
AI_MONTHLY_RESERVED_USD_LIMIT = 4.50
AI_MIN_RESERVE_MICRO = 5000
AI_REQUEST_TIMEOUT = 20.0
AI_PROBE_TIMEOUT = 5
AI_ALERT_INTERVAL = 900
AI_RECHECK_INTERVAL = 300
AI_PROBE_TTL = 3600


def selected_model():
    return os.getenv("OPENAI_MODEL", "").strip() or NANO_MODEL


def api_key():
    return os.getenv("OPENAI_API_KEY", "").strip().strip('"').strip("'")


def owner_chat_id():
    return os.getenv("OPENAI_OWNER_CHAT_ID", "").strip()


def deployment_id():
    return os.getenv("RAILWAY_DEPLOYMENT_ID", "local")


def commit_sha():
    return os.getenv("RAILWAY_GIT_COMMIT_SHA", "unknown")


@dataclass(frozen=True, repr=False)
class Settings:
    BOT_TOKEN: str
    DATABASE_URL: str
    ALLOWED_CHAT_ID: int
    DRY_RUN: bool
    TEST_ADMINS: bool
    TEST_FORCE_REGULAR: bool
    TEST_FORCE_REGULAR_USER_ID: int
    TEST_FORCE_REGULAR_CHAT_ID: int
    AI_SHADOW_ENABLED: bool
    AI_MODERATION_ENABLED: bool
    OPENAI_API_KEY: str
    AI_MODEL: str


def load_settings():
    # Preserve evaluation order, KeyError/ValueError and distinct whitespace rules.
    return Settings(
        BOT_TOKEN=os.environ["BOT_TOKEN"],
        DATABASE_URL=os.environ["DATABASE_URL"],
        ALLOWED_CHAT_ID=int(os.environ["ALLOWED_CHAT_ID"]),
        DRY_RUN=os.getenv("DRY_RUN", "true").strip().lower() != "false",
        TEST_ADMINS=os.getenv("TEST_ADMINS", "false").strip().lower() == "true",
        TEST_FORCE_REGULAR=os.getenv("TEST_FORCE_REGULAR", "false").strip().lower() == "true",
        TEST_FORCE_REGULAR_USER_ID=int(os.getenv("TEST_FORCE_REGULAR_USER_ID", "0")),
        TEST_FORCE_REGULAR_CHAT_ID=int(os.getenv("TEST_FORCE_REGULAR_CHAT_ID", "0")),
        AI_SHADOW_ENABLED=os.getenv("AI_SHADOW_ENABLED", "false").lower() == "true",
        AI_MODERATION_ENABLED=os.getenv("AI_MODERATION_ENABLED", "false").lower() == "true",
        OPENAI_API_KEY=api_key(),
        AI_MODEL=selected_model(),
    )


def cached_luna_rate(input_rate):
    return Decimal(os.getenv("OPENAI_LUNA_CACHED_USD_PER_MILLION", str(input_rate)))


def rates(model):
    # Never apply the nano estimate to another model.
    if model == NANO_MODEL:
        prefix, defaults = "OPENAI_NANO_", ("0.05", "0.40")
    elif model == LUNA_MODEL:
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


@dataclass(frozen=True, repr=False)
class Runtime(Settings):
    """Per-call snapshot including the clock and existing budget overrides."""
    datetime: type
    AI_MAX_REQUESTS_DAY: int
    AI_MAX_REQUESTS_MONTH: int
    AI_MONTHLY_RESERVED_USD_LIMIT: float
