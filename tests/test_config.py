"""Configuration contract captured from 363c5ee. No credentials or live services."""
import logging
import os
import runpy
import subprocess
import sys
from dataclasses import FrozenInstanceError
from decimal import Decimal, InvalidOperation
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import ai_support
import bot
from config import constants, settings

ROOT = Path(__file__).resolve().parents[1]
MINIMAL = {"BOT_TOKEN": "test-telegram-marker", "DATABASE_URL": "test-db-marker",
           "ALLOWED_CHAT_ID": "-123"}


@pytest.fixture(autouse=True)
def isolated_environment():
    with patch.dict(os.environ, MINIMAL, clear=True):
        yield


def test_defaults():
    cfg = settings.load_settings()
    assert cfg.BOT_TOKEN == MINIMAL["BOT_TOKEN"]
    assert cfg.DATABASE_URL == MINIMAL["DATABASE_URL"]
    assert cfg.ALLOWED_CHAT_ID == -123
    assert cfg.DRY_RUN is True
    assert cfg.TEST_ADMINS is cfg.TEST_FORCE_REGULAR is False
    assert cfg.TEST_FORCE_REGULAR_USER_ID == cfg.TEST_FORCE_REGULAR_CHAT_ID == 0
    assert cfg.AI_SHADOW_ENABLED is cfg.AI_MODERATION_ENABLED is False
    assert cfg.OPENAI_API_KEY == ""
    assert cfg.AI_MODEL == "gpt-5-nano"
    assert settings.owner_chat_id() == ""
    assert settings.deployment_id() == "local"
    assert settings.commit_sha() == "unknown"


@pytest.mark.parametrize("name", list(MINIMAL))
def test_required_missing(name):
    del os.environ[name]
    with pytest.raises(KeyError) as exc:
        settings.load_settings()
    assert exc.value.args == (name,)


def test_missing_order():
    os.environ.clear()
    with pytest.raises(KeyError, match="BOT_TOKEN"):
        settings.load_settings()


def test_empty_strings_are_not_missing():
    os.environ.update(BOT_TOKEN="", DATABASE_URL="", ALLOWED_CHAT_ID="0")
    cfg = settings.load_settings()
    assert cfg.BOT_TOKEN == cfg.DATABASE_URL == ""
    assert cfg.ALLOWED_CHAT_ID == 0


@pytest.mark.parametrize("raw,dry,test,ai", [
    ("true", True, True, True), ("TrUe", True, True, True),
    (" true ", True, True, False), (" FALSE ", False, False, False),
    ("false", False, False, False), ("", True, False, False),
    ("0", True, False, False), ("yes", True, False, False),
])
def test_original_boolean_rules(raw, dry, test, ai):
    for name in ("DRY_RUN", "TEST_ADMINS", "TEST_FORCE_REGULAR",
                 "AI_MODERATION_ENABLED", "AI_SHADOW_ENABLED"):
        os.environ[name] = raw
    cfg = settings.load_settings()
    assert cfg.DRY_RUN is dry
    assert cfg.TEST_ADMINS is cfg.TEST_FORCE_REGULAR is test
    assert cfg.AI_MODERATION_ENABLED is cfg.AI_SHADOW_ENABLED is ai


@pytest.mark.parametrize("name", ["ALLOWED_CHAT_ID", "TEST_FORCE_REGULAR_USER_ID",
                                  "TEST_FORCE_REGULAR_CHAT_ID"])
@pytest.mark.parametrize("value", ["", "1.0", "bad"])
def test_invalid_integers(name, value):
    os.environ[name] = value
    with pytest.raises(ValueError):
        settings.load_settings()


def test_snapshot_isolation_and_lazy_reads():
    first = settings.load_settings()
    os.environ.update(ALLOWED_CHAT_ID=" -456 ", TEST_FORCE_REGULAR_USER_ID=" +42 ",
                      TEST_FORCE_REGULAR_CHAT_ID="-987", OPENAI_MODEL=" gpt-6-luna ",
                      OPENAI_OWNER_CHAT_ID=" 42 ", RAILWAY_DEPLOYMENT_ID="new",
                      RAILWAY_GIT_COMMIT_SHA="abcdef")
    second = settings.load_settings()
    assert first.ALLOWED_CHAT_ID == -123 and first.AI_MODEL == "gpt-5-nano"
    assert second.ALLOWED_CHAT_ID == -456 and second.AI_MODEL == "gpt-6-luna"
    assert second.TEST_FORCE_REGULAR_CHAT_ID == -987 and second.TEST_FORCE_REGULAR_USER_ID == 42
    assert settings.owner_chat_id() == "42"
    assert (settings.deployment_id(), settings.commit_sha()) == ("new", "abcdef")
    with pytest.raises(FrozenInstanceError):
        second.DRY_RUN = False


@pytest.mark.parametrize("value,expected", [
    ("", "gpt-5-nano"), ("  ", "gpt-5-nano"), (" custom ", "custom"),
    ("GPT-6-LUNA", "GPT-6-LUNA"), (" gpt-6-luna ", "gpt-6-luna"),
])
def test_model_compatibility(value, expected):
    os.environ["OPENAI_MODEL"] = value
    assert ai_support.selected_model() == settings.load_settings().AI_MODEL == expected


def test_rates_dynamic_and_decimal():
    assert ai_support.rates("gpt-5-nano") == (Decimal("0.05"), Decimal("0.40"))
    assert ai_support.rates("gpt-6-luna") is None
    assert ai_support.rates("unknown") is None
    os.environ.update(OPENAI_LUNA_INPUT_USD_PER_MILLION="1.23",
                      OPENAI_LUNA_OUTPUT_USD_PER_MILLION="100000")
    assert ai_support.rates("gpt-6-luna") == (Decimal("1.23"), Decimal("100000"))
    assert settings.cached_luna_rate(Decimal("1.23")) == Decimal("1.23")
    os.environ["OPENAI_LUNA_CACHED_USD_PER_MILLION"] = ""
    with pytest.raises(InvalidOperation):
        settings.cached_luna_rate(Decimal("1.23"))


@pytest.mark.parametrize("bad", ["", "0", "-2", "NaN", "inf", "100001", "bad"])
def test_bad_rate_disables_pricing(bad):
    os.environ["OPENAI_NANO_OUTPUT_USD_PER_MILLION"] = bad
    assert ai_support.rates("gpt-5-nano") is None


def test_limits_not_read_from_env():
    os.environ.update(AI_MAX_REQUESTS_DAY="0", AI_MAX_REQUESTS_MONTH="0",
                      AI_MONTHLY_RESERVED_USD_LIMIT="0")
    module = runpy.run_path(str(ROOT / "bot.py"))
    assert (module["AI_MAX_REQUESTS_DAY"], module["AI_MAX_REQUESTS_MONTH"],
            module["AI_MONTHLY_RESERVED_USD_LIMIT"]) == (100, 900, 4.5)
    assert (module["MUTE_HOURS"], module["NEWCOMER_HOURS"], module["NOTICE_TTL_SECONDS"],
            module["VIOLATION_RESET_DAYS"], module["HISTORY_RETENTION_DAYS"]) == (24, 24, 60, 14, 30)
    assert module["AI_MAX_BODY_CHARS"] == 1600
    assert constants.AI_BUDGET_LOCK_ID == 81827142
    assert (settings.AI_REQUEST_TIMEOUT, settings.AI_PROBE_TIMEOUT) == (20.0, 5)
    assert ai_support.reserve_micro((Decimal(0), Decimal(0)), {"max_output_tokens": 1200}) == 5000


def test_entrypoint_redacts_secrets(caplog):
    os.environ.update(OPENAI_API_KEY='  "test-key-marker"  ', OPENAI_MODEL="gpt-6-luna")
    caplog.set_level(logging.INFO)
    builder = Mock()
    app = builder.return_value
    for name in ("token", "update_queue", "get_updates_request", "post_init", "post_shutdown"):
        getattr(app, name).return_value = app
    with patch("telegram.ext.ApplicationBuilder", builder):
        namespace = runpy.run_path(str(ROOT / "bot.py"), run_name="__main__")
    app.token.assert_called_once_with(MINIMAL["BOT_TOKEN"])
    app.build.return_value.run_polling.assert_called_once_with(allowed_updates=bot.Update.ALL_TYPES)
    assert namespace["OPENAI_API_KEY"] == "test-key-marker"
    assert "DIAG_BOOT" in caplog.text and "model=gpt-6-luna" in caplog.text
    for value in ("test-key-marker", MINIMAL["BOT_TOKEN"], MINIMAL["DATABASE_URL"]):
        assert value not in caplog.text and value not in repr(settings.load_settings())


def test_clean_interpreter_imports_no_network():
    # Start with no inherited deployment variables and no cached configuration modules.
    script = """
import os, sys
def audit(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
        raise AssertionError(event)
sys.addaudithook(audit)
import config.settings, config.constants, ai_support
assert 'bot' not in sys.modules
os.environ.update(BOT_TOKEN='', DATABASE_URL='', ALLOWED_CHAT_ID='-1', OPENAI_MODEL='gpt-6-luna')
import bot
assert bot.ALLOWED_CHAT_ID == -1 and bot.AI_MODEL == 'gpt-6-luna'
os.environ['OPENAI_MODEL'] = 'gpt-5-nano'
assert bot.AI_MODEL == 'gpt-6-luna' and ai_support.selected_model() == 'gpt-5-nano'
import evaluation.run
"""
    subprocess.run([sys.executable, "-c", script], env={}, cwd=ROOT, check=True, timeout=20)
