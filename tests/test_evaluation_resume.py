import json
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from evaluation import run

PRICES = Decimal("0.05"), Decimal("0.40"), Decimal("0.05")


@pytest.fixture
def scenario(monkeypatch):
    monkeypatch.delenv("EVAL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("EVAL_RETRY_ID", raising=False)
    monkeypatch.setattr(run.bot, "AI_MODEL", run.MODEL)
    monkeypatch.setattr(run.ai_support, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(run, "score", AsyncMock())
    conn = AsyncMock()
    conn.fetchval.return_value = 100
    return conn, run.baseline()


def test_retry_after():
    assert run.retry_delay("720", 0) == 720
    assert run.retry_delay("Thu, 01 Jan 1970 00:10:00 GMT", 0) == 600
    for value in (None, "invalid", "-10", "2", "NaN"):
        assert run.retry_delay(value, 0) == 300


@pytest.mark.parametrize("value", ["0", "-2", "nan", "inf"])
def test_unsafe_intervals(monkeypatch, value):
    monkeypatch.setenv("EVAL_INTERVAL_SECONDS", value)
    with pytest.raises(SystemExit):
        run.interval()


async def test_post_429_and_stop(scenario, monkeypatch, capsys):
    conn, rows = scenario
    response = httpx.Response(429, headers={"Retry-After": "600"},
                              json={"error": {"code": "rate_limit_exceeded"}})
    monkeypatch.setattr(run.Meter.__bases__[0], "post", AsyncMock(return_value=response))

    async def limited(row, *args, **kwargs):
        async with run.Meter() as meter:
            meter.row = row
            await meter.post("https://example.invalid")

    run.score.side_effect = limited
    assert await run.evaluate(conn, rows, PRICES, "", "run", 0) == "http_429"
    saved = json.loads(conn.execute.await_args.args[-1])
    assert saved["status"] == "http_429" and saved["rate_limited"]
    assert saved["retry_after_s"] == 600
    assert await run.evaluate(conn, rows, PRICES, "", "run", 5000) == "rate_limit_cooldown"
    run.score.assert_awaited_once()
    output = capsys.readouterr().out
    assert "attempts=1 left=99" in output and "remaining_usd=0.995000" in output


def records():
    ids = [1, 21, 41, 61, 81, 2, 22, 42, 62, 82, 3, 23, 43]
    return [dict(update_id=-i, model=run.MODEL, cost=5000, saved_epoch=1,
                 result=json.dumps(dict(id=i, status="http_429" if i == 43 else "ok",
                                        luna="" if i == 43 else "allow"))) for i in ids]


async def restore(conn, rows, entries):
    conn.fetchval.side_effect = [True, run.specification(rows, PRICES)]
    conn.fetch.return_value = entries
    spent = await run.restore(conn, rows, "test", PRICES, "run")
    conn.fetchval.side_effect = None
    return spent


async def test_legacy_resume(scenario, monkeypatch, tmp_path):
    conn, rows = scenario
    spent = await restore(conn, rows, records())
    assert spent == 65000
    assert len(list(run.candidates(rows))) == 87
    monkeypatch.setenv("EVAL_RETRY_ID", "43")
    assert next(run.candidates(rows)) == (rows[42], True)
    conn.fetchval.return_value = 1
    conn.execute.return_value = "UPDATE 1"

    async def success(row, *args, retry):
        assert row["id"] == 43 and retry
        row.update(status="ok", luna="violation", input_tokens=100, output_tokens=10,
                   cost_usd=0.000009, luna_ms=42)

    run.score.side_effect = success
    async def wait(coro, timeout):
        coro.close()
        assert timeout == 10
        raise TimeoutError
    monkeypatch.setattr(run.asyncio, "wait_for", wait)
    assert await run.evaluate(conn, rows, PRICES, "", "run", spent) == "daily_limit"
    run.score.assert_awaited_once()
    payload = conn.execute.await_args.args[-1]
    assert json.loads(payload)["attempts"] == 2
    rows = run.baseline()
    spent = await restore(conn, rows, records() + [dict(update_id=-143, model=run.MODEL,
                                                       cost=9, result=payload)])
    assert spent == 65009
    assert run.progress(rows, spent) == 14
    assert all(r["id"] not in {-v["update_id"] for v in records()} for r, _ in run.candidates(rows))
    run.emit(rows, tmp_path, "test")
    assert "Попытки — 14" in (tmp_path / "report.md").read_text()


@pytest.mark.parametrize("status", ["transport_error", "reserved_no_result", "invalid_response",
                                    "http_500", "ok"])
def test_no_unsafe_retry(scenario, monkeypatch, status):
    _, rows = scenario
    rows[42].update(status=status, attempts=1)
    monkeypatch.setenv("EVAL_RETRY_ID", "43")
    assert all(r["id"] != 43 for r, _ in run.candidates(rows))


async def test_lost_retry_never_repeated(scenario, monkeypatch):
    conn, rows = scenario
    monkeypatch.setenv("EVAL_RETRY_ID", "43")
    spent = await restore(conn, rows, records()+[dict(update_id=-143, model=run.MODEL,
                                                    cost=5000, result=None)])
    assert spent == 70000 and rows[42]["status"] == "reserved_no_result"
    assert all(r["id"] != 43 for r, _ in run.candidates(rows))


async def test_attempt_limit_includes_retry(scenario):
    conn, rows = scenario
    for r in rows[:99]:
        r.update(status="ok", attempts=1)
    rows[42]["attempts"] = 2
    assert await run.evaluate(conn, rows, PRICES, "", "run", 100) == "attempt_limit"
    run.score.assert_not_awaited()


async def test_retry_budget_exhausted(scenario, monkeypatch):
    conn, rows = scenario
    monkeypatch.setenv("EVAL_RETRY_ID", "43")
    await restore(conn, rows, records())
    assert await run.evaluate(conn, rows, PRICES, "", "run", 999999) == "stage_budget"
    run.score.assert_not_awaited()


async def test_shutdown_before_next_request(scenario):
    conn, rows = scenario
    event = run.asyncio.Event()
    event.set()
    assert await run.evaluate(conn, rows, PRICES, "", "run", 0, event) == "shutdown"
    run.score.assert_not_awaited()


def test_429_quota_not_retryable(scenario, monkeypatch):
    _, rows = scenario
    rows[42].update(status="http_429", attempts=1, rate_limited=False)
    monkeypatch.setenv("EVAL_RETRY_ID", "43")
    assert all(r["id"] != 43 for r, _ in run.candidates(rows))
