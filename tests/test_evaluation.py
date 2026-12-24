import json
from decimal import Decimal

import httpx

import ai_support
from evaluation import run
from evaluation.quality import baseline, metrics, report


def test_evaluation_baseline(tmp_path):
    rows = baseline()
    assert metrics(rows, "heuristic")[:9] == [
        100, 11, 35, 5, 49, "46.00%", "68.75%", "18.33%", "28.95%"]
    assert metrics(rows, "luna")[0] == 0
    assert sum(r["expected"] == "delete_only" for r in rows) == 5
    report(rows, tmp_path)
    assert len((tmp_path / "results.csv").read_text().splitlines()) == 101


async def test_full_offline_replay(ai, monkeypatch, tmp_path):
    rows = baseline()
    requests = []
    luna = ai
    monkeypatch.setattr(run.bot, "AI_MODEL", run.MODEL)
    monkeypatch.setenv("OPENAI_LUNA_INPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("OPENAI_LUNA_OUTPUT_USD_PER_MILLION", "10")
    httpx.AsyncClient.return_value.get.return_value = httpx.Response(
        200, request=httpx.Request("GET", "https://example.invalid"), json={"id": run.MODEL})

    async def fake_post(self, url, **kw):
        data = kw["json"]
        assert data["model"] == run.MODEL
        payload = json.loads(data["input"])
        assert not {"id", "expected", "category"} & payload.keys()
        requests.append(payload["message"])
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            **luna.post.return_value.json(), "usage": {"input_tokens": 100, "output_tokens": 10,
            "input_tokens_details": {"cached_tokens": 50}}})

    monkeypatch.setattr(run.Meter.__bases__[0], "post", fake_post)
    prices = (*ai_support.rates(run.MODEL), Decimal(1))
    for row in rows:
        await run.score(row, luna.ctx.application, prices)
        assert row["status"] == "ok"
        assert row["cost_usd"] == 0.00025
        assert row["luna_ms"] >= 0
    assert len(set(requests)) == 100
    await run.score(rows[0], luna.ctx.application, prices)
    assert len(requests) == 100
    report(rows, tmp_path)
    assert "Эвристика на парах" in (tmp_path / "report.md").read_text()


async def test_paid_guards(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    prices = (Decimal(2), Decimal(10), Decimal(1))
    monkeypatch.setattr(run, "config", lambda: ("offline", "test", prices))
    monkeypatch.setattr(run.bot, "AI_MODEL", run.MODEL)
    monkeypatch.setattr(run.bot, "OPENAI_API_KEY", "")
    monkeypatch.setattr(run.bot, "AI_SHADOW_ENABLED", False)
    monkeypatch.setattr(ai_support, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(run, "score", AsyncMock())
    connection = AsyncMock()

    @asynccontextmanager
    async def acquire():
        yield connection

    @asynccontextmanager
    async def pool(*args, **kwargs):
        yield SimpleNamespace(acquire=acquire)

    monkeypatch.setattr(run.asyncpg, "create_pool", pool)
    for mode, consent, spent, remaining in [
        ("check", "LUNA-100", 0, 100), ("run", "no", 0, 100),
        ("run", "LUNA-100", 999999, 100), ("run", "LUNA-100", 0, 0),
    ]:
        connection.fetchval.side_effect = [True, spent, [], remaining]
        monkeypatch.setattr("builtins.input", lambda prompt: consent)
        await run.run(SimpleNamespace(mode=mode, out=tmp_path))
        run.score.assert_not_awaited()
