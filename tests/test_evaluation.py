import pytest
from unittest.mock import AsyncMock
from types import SimpleNamespace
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


@pytest.fixture
def service(monkeypatch):
    for k, v in dict(EVAL_ENV="test", RAILWAY_ENVIRONMENT_ID="env-test",
                     RAILWAY_ENVIRONMENT_NAME="test", RAILWAY_SERVICE_NAME="luna-evaluation",
                     RAILWAY_GIT_BRANCH="test/reliability-stage-1", EVAL_CONFIRM="LUNA-100").items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(run.bot, "AI_MODEL", run.MODEL)
    monkeypatch.setattr(ai_support, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(run, "score", AsyncMock())
    return Decimal(2), Decimal(10), Decimal(1)


@pytest.mark.parametrize("key,bad", [
    ("EVAL_CONFIRM", ""), ("EVAL_CONFIRM", "luna-100"), ("RAILWAY_ENVIRONMENT_NAME", "production"),
    ("RAILWAY_ENVIRONMENT_NAME", ""), ("RAILWAY_ENVIRONMENT_ID", ""), ("EVAL_ENV", "prod"),
    ("RAILWAY_SERVICE_NAME", "bot"), ("RAILWAY_GIT_BRANCH", "main"),
])
async def test_refuse_unsafe_environment(service, monkeypatch, key, bad):
    monkeypatch.setenv(key, bad)
    with pytest.raises(SystemExit):
        await run.run(SimpleNamespace(mode="run"))
    ai_support.available.assert_not_awaited()
    run.score.assert_not_awaited()


async def test_db_marker_required(service):
    conn = AsyncMock()
    conn.fetchrow.return_value = None
    with pytest.raises(SystemExit):
        await run.restore(conn, baseline(), "env-test", service, "run")
    conn.execute.assert_not_awaited()
    ai_support.available.assert_not_awaited()


@pytest.mark.parametrize("mode,spent,remaining", [
    ("check", 0, 100), ("run", 999999, 100), ("run", 0, 0)])
async def test_paid_guards(service, mode, spent, remaining):
    conn = AsyncMock()
    conn.fetchval.return_value = remaining
    await run.evaluate(conn, baseline(), service, "", mode, spent)
    run.score.assert_not_awaited()


async def test_restore_and_logs(service, tmp_path, capsys):
    conn = AsyncMock()
    conn.fetchval.side_effect = [True, run.specification(baseline(), service)]
    conn.fetch.return_value = [
        dict(update_id=-1, model=run.MODEL, cost=10, result=json.dumps({"status":"ok","luna":"allow"})),
        dict(update_id=-2, model=run.MODEL, cost=5000, result=None)]
    rows = baseline()
    spent = await run.restore(conn, rows, "env-test", service, "run")
    assert spent == 5010
    assert rows[0]["luna"] == "allow"
    assert rows[1]["status"] == "reserved_no_result"
    run.emit(rows, tmp_path, "interrupted")
    output = capsys.readouterr().out
    assert output.count("EVAL_ROW ") == 100
    assert "EVAL_REPORT |Luna|Все|1|" in output
    assert "reserved_no_result" in output
