import json
from collections import Counter
from pathlib import Path

import httpx
import pytest

import ai_support
import bot


def response(status, data):
    return httpx.Response(status, request=httpx.Request("GET", "https://example.invalid"), json=data)


@pytest.fixture
def luna(ai, monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(bot, "AI_MODEL", ai_support.selected_model())
    monkeypatch.setenv("OPENAI_OWNER_CHAT_ID", "12345")
    # Synthetic prices for unit tests only.
    monkeypatch.setenv("OPENAI_LUNA_INPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("OPENAI_LUNA_OUTPUT_USD_PER_MILLION", "10")
    httpx.AsyncClient.return_value.get.return_value = response(200, {"id": "gpt-6-luna"})
    ai.msg.text = "Сегодня вечером встреча"
    return ai


async def check(case):
    return await bot.ai_shadow_check(case.msg, case.msg.text, 7, case.ctx.application)


def test_default_model(monkeypatch):
    assert ai_support.selected_model() == "gpt-5-nano"
    monkeypatch.setenv("OPENAI_MODEL", "  ")
    assert ai_support.selected_model() == "gpt-5-nano"


async def test_nano_compatible_request(ai):
    await check(ai)
    payload = ai.post.await_args.kwargs["json"]
    assert payload["model"] == "gpt-5-nano"
    assert payload["reasoning"] == {"effort": "minimal"}


async def test_luna_contract_and_estimate(luna):
    body = luna.post.return_value.json()
    body.update(status="completed", usage={"input_tokens": 1000, "output_tokens": 200})
    luna.post.return_value = response(200, body)
    result, _ = await check(luna)
    assert result["confidence"] == 0.95
    assert luna.post.await_args.args[0] == "https://api.openai.com/v1/responses"
    request = luna.post.await_args.kwargs["json"]
    assert request["model"] == "gpt-6-luna"
    assert "reasoning" not in request
    fmt = request["text"]["format"]
    assert fmt["strict"] and fmt["type"] == "json_schema"
    assert set(fmt["schema"]["required"]) == set(result)
    row = luna.pool.query("SELECT * FROM ai_request_budget").fetchone()
    assert row["model"] == "gpt-6-luna"
    assert row["estimated_micro"] == 4000
    assert row["reserved_micro"] > 12000


@pytest.mark.parametrize("rate", ["", "0", "-1", "NaN", "bad", "Infinity"])
async def test_unpriced_luna(luna, monkeypatch, rate):
    monkeypatch.setenv("OPENAI_LUNA_INPUT_USD_PER_MILLION", rate)
    assert await check(luna) is None
    luna.post.assert_not_awaited()
    luna.tg.send_message.assert_awaited_once()
    assert not luna.pool.query("SELECT * FROM ai_request_budget").fetchall()


async def test_previous_reservations_count_across_models(luna):
    luna.pool.query("INSERT INTO ai_request_budget VALUES (?,?,?,?,?,?)",
                    "2026-05", "2026-05-01", 1, "gpt-5-nano", 4495000, 10)
    assert await check(luna) is None
    luna.post.assert_not_awaited()
    luna.tg.send_message.assert_not_awaited()


@pytest.mark.parametrize("status", [200, 401, 403, 404, 429, 503])
async def test_probe_failure_throttled(luna, status):
    get = httpx.AsyncClient.return_value.get
    get.return_value = response(status, {"id": "wrong", "error": "private details"})
    for _ in range(2):
        assert await check(luna) is None
    get.assert_awaited_once()
    assert get.await_args.args[0].endswith("/v1/models/gpt-6-luna")
    luna.post.assert_not_awaited()
    luna.tg.send_message.assert_awaited_once()
    owner, notice = luna.tg.send_message.await_args.args
    assert owner == 12345
    assert "private details" not in notice and "offline-only" not in notice
    luna.ctx.application.bot_data["ai_check_after"] = 0
    get.return_value = response(200, {"id": "gpt-6-luna"})
    assert await check(luna) is not None


@pytest.mark.parametrize("problem", ["timeout", "incomplete", "invalid", "404"])
async def test_generation_alert(luna, problem):
    if problem == "timeout":
        luna.post.side_effect = httpx.ReadTimeout("private details")
    elif problem == "incomplete":
        luna.post.return_value = response(200, dict(luna.post.return_value.json(), status="incomplete"))
    elif problem == "invalid":
        luna.verdict(confidence=-1)
    else:
        luna.post.return_value = response(404, {"error": {"code": "model_not_found"}})
    await luna.process()
    luna.tg.send_message.assert_awaited_once()
    assert luna.tg.send_message.await_args.args[0] == 12345
    assert not luna.history()


async def test_notification_failure_isolated(luna):
    luna.tg.send_message.side_effect = RuntimeError("offline")
    luna.post.side_effect = httpx.ReadTimeout("offline")
    await luna.process()
    luna.tg.send_message.assert_awaited_once()
    assert luna.member()["message_count"] == 1


def test_evaluation_dataset():
    path = Path(__file__).parents[1] / "evaluation/messages.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    assert [r["id"] for r in rows] == list(range(1, 101))
    assert len({r["message"] for r in rows}) == 100
    assert Counter(r["category"] for r in rows) == dict.fromkeys(
        ("ordinary", "explicit", "hidden", "quote", "ambiguous"), 20)
    for row in rows:
        assert bool(row["visible_quote"]) == (row["category"] == "quote")
        assert set(row["expected"]) == {"message_spam", "quoted_spam", "intentional_promotion"}
        assert all(type(v) is bool for v in row["expected"].values())
        assert not row["expected"]["quoted_spam"] or row["visible_quote"]


async def test_rejected_parameter_pauses_generation(luna):
    luna.post.return_value = response(400, {"error": {"code": "unsupported_parameter"}})
    await luna.process()
    luna.update.update_id += 1
    await luna.process()
    luna.post.assert_awaited_once()
    luna.tg.send_message.assert_awaited_once()
    assert luna.member()["message_count"] == 2


async def test_no_owner_no_public_alert(luna, monkeypatch):
    monkeypatch.delenv("OPENAI_OWNER_CHAT_ID")
    luna.post.side_effect = httpx.ReadTimeout("private")
    assert await check(luna) is None
    luna.tg.send_message.assert_not_awaited()
