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
    for k, v in dict(EVAL_ENV="test", RAILWAY_ENVIRONMENT_ID=run.TEST_ENVIRONMENT,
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


@pytest.fixture
def railway(service, monkeypatch):
    for key, value in dict(
        RAILWAY_PROJECT_ID="project", EVAL_DB_PROJECT_ID="project",
        EVAL_DB_ENVIRONMENT_ID=run.TEST_ENVIRONMENT,
        EVAL_DB_PRIVATE_DOMAIN="pg.railway.internal", EVAL_DB_NAME="railway",
        EVAL_TEST_DATABASE_URL="postgresql://user:sample@pg.railway.internal:5432/railway",
    ).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("EVAL_CONFIRM")
    pool = AsyncMock()
    monkeypatch.setattr(run.asyncpg, "create_pool", pool)
    return pool


@pytest.mark.parametrize("key,value", [
    ("RAILWAY_ENVIRONMENT_ID", "some-other-test"),
    ("RAILWAY_ENVIRONMENT_ID", run.TEST_ENVIRONMENT+" "),
    ("EVAL_DB_ENVIRONMENT_ID", "wrong"),
    ("EVAL_DB_PROJECT_ID", "wrong"),
    ("RAILWAY_PROJECT_ID", ""),
    ("EVAL_DB_PRIVATE_DOMAIN", "other.railway.internal"),
    ("EVAL_DB_NAME", "other"),
    ("EVAL_TEST_DATABASE_URL", "postgresql://a:b@pg.railway.internal/railway?host=other"),
    ("EVAL_TEST_DATABASE_URL", "postgresql://a:b@external.example/railway"),
])
async def test_refuse_before_connection(railway, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit):
        await run.run(SimpleNamespace(mode="prepare"))
    railway.assert_not_called()
    ai_support.available.assert_not_awaited()


async def test_prepare_without_openai(railway, monkeypatch, capsys):
    from unittest.mock import MagicMock
    conn = MagicMock()
    conn.fetchval = AsyncMock(side_effect=["railway", False, True])
    conn.execute = AsyncMock()
    pool = MagicMock()
    pool.return_value.__aenter__.return_value = MagicMock()
    pool.return_value.__aenter__.return_value.acquire.return_value.__aenter__.return_value = conn
    monkeypatch.setattr(run.asyncpg, "create_pool", pool)
    monkeypatch.setattr(run, "config", lambda: pytest.fail("unexpected OpenAI configuration"))
    await run.run(SimpleNamespace(mode="prepare"))
    assert "EVAL_DB_READY" in capsys.readouterr().out
    assert any("CREATE TABLE" in call.args[0] for call in conn.execute.await_args_list)
    ai_support.available.assert_not_awaited()
    run.score.assert_not_awaited()


@pytest.mark.parametrize("answers", [["different"], ["railway", True, False]])
async def test_wrong_database_or_existing_guard_no_writes(railway, answers):
    from unittest.mock import MagicMock
    conn = MagicMock()
    conn.fetchval = AsyncMock(side_effect=answers)
    conn.execute = AsyncMock()
    with pytest.raises(SystemExit):
        await run.verify_database(conn, "railway", True)
    assert all(call.args[0].startswith("SELECT") for call in conn.execute.await_args_list)
