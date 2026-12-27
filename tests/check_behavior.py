"""Compare complete handler traces to stage 2.1 in two fresh offline interpreters."""
import asyncio
import json
import logging
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

ROOT = Path(__file__).resolve().parents[1]
BASE = "cd9901661adc7bc0e539d4fa3f43ce15ede3e7bc"


async def collect():
    def guard(event, args):
        if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
            raise RuntimeError("Network disabled")

    sys.addaudithook(guard)
    sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
    import pytest
    import conftest as fixtures
    from conftest import bot

    logging.disable(logging.CRITICAL)
    rows = (ROOT / "evaluation/messages.jsonl").read_text().splitlines()
    assert len(rows) == 100
    traces = {}
    for mode in ("local", "active", "simulation", "failure"):
        for new in (False, True):
            with pytest.MonkeyPatch.context() as patch:
                fixtures.offline.__wrapped__(patch)
                cases = fixtures.case.__wrapped__(patch)
                case = next(cases)
                try:
                    if mode == "active":
                        fixtures.luna.__wrapped__(fixtures.ai.__wrapped__(case, patch), patch)
                    if mode == "simulation":
                        patch.setattr(bot, "DRY_RUN", True)
                    if mode == "failure":
                        case.tg.restrict_chat_member.side_effect = TimeoutError()
                        case.tg.ban_chat_member.side_effect = TimeoutError()
                    if new:
                        await bot.save_join(-100, 42, case.now, case.pool)
                    calls = Mock()
                    calls.attach_mock(case.msg.delete, "delete")
                    calls.attach_mock(case.tg, "telegram")
                    # Preserve ordering and parameters as well as the literal SQL inventory.
                    statements = []
                    query = case.pool.query

                    def trace(sql, *args):
                        if "moderation_jobs" not in sql:
                            statements.append((sql, args))
                        return query(sql, *args)

                    case.pool.query = trace
                    steps = []
                    for raw in rows:
                        row = json.loads(raw)
                        labels = row["expected"]
                        case.verdict(labels["message_spam"], labels["intentional_promotion"],
                                     labels["quoted_spam"])
                        case.msg.text = row["message"]
                        quote = row["visible_quote"]
                        case.msg.quote = SimpleNamespace(text=quote) if quote else None
                        case.update.update_id = case.msg.message_id = row["id"]
                        await case.process()
                        # Compare first processing directly. The inbox now rejects a duplicate
                        # before reading roles or inserting a legacy claim.
                        n_sql = len(statements)
                        n_calls = len(calls.mock_calls)
                        await case.process()
                        assert all(call[0] == "telegram.get_chat_member" for call in calls.mock_calls[n_calls:])
                        assert all("INSERT INTO moderation_updates" in sql for sql, _ in statements[n_sql:])
                        del statements[n_sql:]
                        del calls.mock_calls[n_calls:]
                        steps.append(([str(call) for call in calls.mock_calls], dict(case.member()),
                                      case.post.await_count, len(case.tasks)))
                        calls.reset_mock()
                    case.pool.query = query
                    tables = ("moderation_updates", "moderation_history", "moderation_simulation",
                              "ai_request_budget")
                    state = {table: [dict(r) for r in case.pool.query("SELECT * FROM " + table)]
                             for table in tables}
                    assert len(state["moderation_updates"]) == 100
                    assert case.post.await_count == (100 if mode == "active" else 0)
                    assert state["moderation_simulation" if mode == "simulation" else "moderation_history"]
                    traces[f"{mode}/{new}"] = (steps, state, statements)
                finally:
                    cases.close()
    for dry in (False, True):
        bot.DRY_RUN = dry
        conn = MagicMock()
        conn.execute = AsyncMock()
        await bot.migrate_schema(conn)
        traces[f"migration/{dry}"] = [call for call in conn.execute.await_args_list
                                      if "moderation_jobs" not in call.args[0]]
    print(json.dumps(traces, default=lambda timestamp: timestamp.isoformat()))


def snapshot(folder):
    return json.loads(subprocess.check_output(
        [sys.executable, "-I", str(Path(__file__).resolve()), "--collect"],
        cwd=folder, env={}, timeout=90))


def compare():
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("bot.py", "ai_support.py", "tests/conftest.py", "config/__init__.py",
                     "config/settings.py", "config/constants.py"):
            path = Path(tmp) / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(subprocess.check_output(["git", "show", f"{BASE}:{name}"], cwd=ROOT))
        before = snapshot(tmp)
    after = snapshot(ROOT)
    for key in before:
        if key.startswith(("local/", "simulation/", "failure/")):
            # Only intended local policy corrections may change the ladder.
            expected = {23, 24, 26, 27, 30, 31, 33, 34, 38, 41, 43, 44, 45, 46, 47,
                        48, 49, 50, 52, 54, 55, 56, 57, 58, 59, 60, 70, 77, 78, 80, 81,
                        82, 84, 87, 89, 91, 92, 93, 94, 96, 97, 98, 100}

            def hits(snapshot):
                if key.startswith("simulation/"):
                    return {i for i, (sql, _) in enumerate_steps(snapshot)
                            if "UPDATE moderation_simulation" in sql}
                return {i for i, (calls, *_) in enumerate(snapshot[0], 1)
                        if any("delete()" in c for c in calls)}

            def enumerate_steps(snapshot):
                i = 0
                for sql, params in snapshot[2]:
                    if "INSERT INTO moderation_updates" in sql:
                        i = params[1]
                    yield i, (sql, params)

            a, b = hits(before[key]), hits(after[key])
            assert a - b == {81,82,84,87,89} and a ^ b == expected, (key, a-b, b-a)
            assert before[key][1]["moderation_updates"] == after[key][1]["moderation_updates"]
            if not key.startswith("simulation/"):
                assert [row["message_id"] for row in after[key][1]["moderation_history"]] == sorted(b)
                assert after[key][0][-1][1]["total_violations"] == len(b)
            print(key, "100 events, verified local policy changes", len(a), "->", len(b))
            continue
        if before[key] != after[key]:
            raise SystemExit(f"Mismatch in {key}")
        print(key, "SQL sequence identical" if key.startswith("migration") else "100 events + duplicates identical")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O")
    if sys.argv[1:] == ["--collect"]:
        asyncio.run(collect())
    else:
        compare()
