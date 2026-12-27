import json
from types import SimpleNamespace as NS

import httpx
import pytest

import bot


@pytest.mark.parametrize("spam,intent,quoted,visible,deleted,penalty", [
    (True, True, False, False, True, True),
    (True, False, False, False, False, False),
    (False, False, True, False, False, False),
    (False, False, True, True, True, False),
    (False, True, True, True, True, True),
    (False, True, False, True, True, True),
    (False, False, False, True, False, False),
])
async def test_quote_decisions(ai, spam, intent, quoted, visible, deleted, penalty):
    ai.msg.reply_to_message = NS(text="Рекламный ответ")
    if visible:
        ai.msg.quote = NS(text="Цитата")
    ai.verdict(spam, intent, quoted)
    await ai.process()
    payload = json.loads(ai.post.await_args.kwargs["json"]["input"])
    assert payload["reply_preview"] == "Рекламный ответ"
    assert payload["visible_quote"] == ("Цитата" if visible else "")
    assert ai.msg.delete.await_count == int(deleted)
    assert len(ai.history()) == int(penalty)
    assert ai.member()["total_violations"] == int(penalty)
    if penalty:
        assert ai.history()[0]["decision_source"] == "ai"


@pytest.mark.parametrize("new", [True, False])
async def test_external_without_quote(ai, new):
    if new:
        await bot.save_join(-100, 42, ai.now, ai.pool)
    ai.msg.external_reply = NS()
    ai.msg.text = "Спасибо"
    await ai.process()
    ai.post.assert_not_awaited()
    ai.msg.delete.assert_awaited_once()
    assert len(ai.history()) == int(new)
    assert ai.tg.send_message.await_count == int(not new)


async def test_shadow_only(ai, monkeypatch):
    monkeypatch.setattr(bot, "AI_MODERATION_ENABLED", False)
    monkeypatch.setattr(bot, "AI_SHADOW_ENABLED", True)
    ai.msg.text = "Добрый день"
    await ai.process()
    await ai.tasks.pop()
    ai.post.assert_awaited_once()
    ai.msg.delete.assert_not_awaited()
    assert not ai.history()


async def test_no_key(ai, monkeypatch):
    monkeypatch.setattr(bot, "OPENAI_API_KEY", "")
    await ai.process()
    ai.post.assert_not_awaited()
    assert ai.history()[0]["decision_source"] == "heuristic"
    assert ai.history()[0]["ai_confidence"] is None


@pytest.mark.parametrize("error", [401, 429, 500, "timeout", "bad_json", "empty",
                                   "confidence", "bool", "wrong_type"])
async def test_api_failure_falls_back(ai, error):
    if error == "timeout":
        ai.post.side_effect = httpx.ReadTimeout("offline")
    elif error in ("confidence", "bool"):
        ai.verdict(confidence=1.1 if error == "confidence" else True)
    elif error == "wrong_type":
        ai.verdict(spam="true")
    else:
        output = [{"content": [{"type": "output_text", "text": "{"}]}] if error == "bad_json" else []
        ai.post.return_value = httpx.Response(error if isinstance(error, int) else 200,
            request=httpx.Request("POST", "https://example.invalid"), json={"output": output})
    await ai.process()
    ai.post.assert_awaited_once()
    assert ai.history()[0]["decision_source"] == "heuristic"
    assert ai.history()[0]["ai_confidence"] is None
    assert ai.pool.query("SELECT COUNT(*) FROM ai_request_budget").fetchone()[0] == 1


async def check(ai):
    return await bot.ai_shadow_check(ai.msg, ai.msg.text, 7, ai.ctx.application)


@pytest.mark.parametrize("monthly,daily,allowed", [
    (99, 99, True), (100, 100, False), (899, 0, True), (900, 0, False),
    (899, 99, True), (900, 100, False),
])
async def test_count_limits(ai, monthly, daily, allowed):
    ai.pool.db.executemany("INSERT INTO ai_request_budget (month, day, update_id) VALUES (?,?,?)", [
        ("2026-05", "2026-05-10" if i < daily else "2026-05-09", i + 100)
        for i in range(monthly)])
    result = await check(ai)
    assert (result is not None) is allowed
    assert ai.post.await_count == int(allowed)
    assert ai.pool.query("SELECT COUNT(*) FROM ai_request_budget").fetchone()[0] == monthly + allowed


@pytest.mark.parametrize("limit,allowed", [(0.004, False), (0.005, True)])
async def test_dollar_reservation(ai, monkeypatch, limit, allowed):
    monkeypatch.setattr(bot, "AI_MONTHLY_RESERVED_USD_LIMIT", limit)
    assert (await check(ai) is not None) is allowed
    assert ai.post.await_count == int(allowed)


async def test_duplicate_update(ai):
    assert await check(ai) is not None
    assert await check(ai) is None
    ai.post.assert_awaited_once()
    assert ai.pool.query("SELECT COUNT(*) FROM ai_request_budget").fetchone()[0] == 1


async def test_budget_stop_uses_rules(ai, monkeypatch):
    monkeypatch.setattr(bot, "AI_MAX_REQUESTS_DAY", 0)
    await ai.process()
    ai.post.assert_not_awaited()
    assert ai.history()[0]["decision_source"] == "heuristic"
    assert ai.history()[0]["ai_confidence"] is None


async def test_low_confidence_does_not_penalize_greeting(ai):
    ai.msg.text = "Добрый день"
    ai.verdict(confidence=0.12)
    await ai.process()
    assert not ai.history()
    ai.msg.delete.assert_not_awaited()
    assert ai.member()["total_violations"] == 0


async def test_confidence_saved(ai):
    ai.verdict(confidence=0.87)
    await ai.process()
    assert ai.history()[0]["ai_confidence"] == 0.87


async def test_openai_404_model_not_found(ai, caplog):
    ai.post.return_value = httpx.Response(
        404, request=httpx.Request("POST", "https://example.invalid"),
        json={"error": {"type": "invalid_request_error", "code": "model_not_found",
                        "message": "private error details"}},
    )
    await ai.process()
    ai.post.assert_awaited_once()
    assert "status=404" in caplog.text and "api_code=model_not_found" in caplog.text
    assert "private error details" not in caplog.text
    assert ai.history()[0]["decision_source"] == "heuristic"
    assert ai.history()[0]["ai_confidence"] is None
    assert ai.pool.query("SELECT COUNT(*) FROM ai_request_budget").fetchone()[0] == 1
