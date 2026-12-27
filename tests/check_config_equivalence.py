"""Offline differential check against the audited commit. Requires local Git history."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = "363c5ee73ffc031174b1e22fa0d75ed2c817240e"
ROOT = Path(__file__).resolve().parents[1]
FILES = ("bot.py", "ai_support.py", "evaluation/run.py", "evaluation/database.py",
         "evaluation/quality.py", "evaluation/messages.jsonl")


def collect():
    import ast
    import os
    import runpy
    from decimal import Decimal
    from unittest.mock import patch

    def offline(event, args):
        if event in {"socket.connect", "socket.sendto", "socket.getaddrinfo"}:
            raise RuntimeError("Network disabled")

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    import ai_support

    minimal = dict(BOT_TOKEN="offline", DATABASE_URL="offline", ALLOWED_CHAT_ID="-1")
    names = (
        "BOT_TOKEN DATABASE_URL ALLOWED_CHAT_ID DRY_RUN TEST_ADMINS TEST_FORCE_REGULAR "
        "TEST_FORCE_REGULAR_USER_ID TEST_FORCE_REGULAR_CHAT_ID AI_SHADOW_ENABLED "
        "AI_MODERATION_ENABLED OPENAI_API_KEY OPENAI_MODEL"
    ).split()
    attrs = names[:-1] + (
        "AI_MODEL AI_MAX_REQUESTS_MONTH AI_MAX_REQUESTS_DAY AI_MONTHLY_RESERVED_USD_LIMIT "
        "AI_MAX_BODY_CHARS DIAG_BUILD NOTICE_TTL_SECONDS NEWCOMER_HOURS MUTE_HOURS "
        "VIOLATION_RESET_DAYS HISTORY_RETENTION_DAYS"
    ).split()
    cases = [minimal, {}] + [{k: v for k, v in minimal.items() if k != key} for key in minimal]
    for name in names:
        for value in ("", " ", " TrUe ", "false", "0", "-123", "unknown", "true",
                      "gpt-6-luna", ' "placeholder" '):
            cases.append({**minimal, name: value})

    snapshots = []
    for case in cases:
        with patch.dict(os.environ, case, clear=True):
            try:
                module = runpy.run_path("bot.py")
                snapshots.append({n: (module[n], type(module[n]).__name__) for n in attrs})
            except (ValueError, KeyError) as exc:
                snapshots.append((type(exc).__name__, exc.args))

    prices = []
    for model in ("gpt-5-nano", "gpt-6-luna", "unknown"):
        for raw in ("", "0", "1", "0.05", "100000", "100001", "NaN", "bad", "Infinity"):
            env = {f"OPENAI_{prefix}_{side}_USD_PER_MILLION": raw
                   for prefix in ("LUNA", "NANO") for side in ("INPUT", "OUTPUT")}
            with patch.dict(os.environ, env, clear=True):
                prices.append(ai_support.rates(model))

    with patch.dict(os.environ, minimal, clear=True):
        from evaluation import run
        from evaluation.quality import message

        rows = run.baseline()
        for row in rows:
            del row["heuristic_ms"]
        requests = []
        for model in ("gpt-5-nano", "gpt-6-luna"):
            run.bot.AI_MODEL = model
            for row in rows:
                ctx = run.bot.build_message_context(message(row), row["message"])
                request = run.bot.build_ai_request(ctx)
                reserve = ai_support.reserve_micro((Decimal("0.25"), Decimal("2")), request)
                requests.append((request, reserve))

    sources = [Path("bot.py"), *Path("database").glob("*.py")]
    sql = [node.value for path in sources for node in ast.walk(ast.parse(path.read_bytes()))
           if isinstance(node, ast.Constant) and isinstance(node.value, str)
           and any(word in node.value.upper() for word in
                   ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "DELETE FROM", "SELECT ", "SET LOCAL "))]
    print(json.dumps(dict(settings=snapshots, prices=prices, baseline=rows,
                          requests=requests, sql_literals=sorted(sql)), default=str))


def snapshot(folder):
    return json.loads(subprocess.check_output(
        [sys.executable, "-I", str(Path(__file__).resolve()), "--collect"], cwd=folder, env={}
    ))


def compare():
    with tempfile.TemporaryDirectory() as tmp:
        for filename in FILES:
            path = Path(tmp) / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(subprocess.check_output(["git", "show", f"{BASE}:{filename}"], cwd=ROOT))
        old = snapshot(tmp)
        current = snapshot(ROOT)
        for key in old:
            if key == "sql_literals":
                extra = [sql for sql in current[key] if "moderation_jobs" in sql]
                print("additional inbox SQL:", len(extra))
                current[key] = [sql for sql in current[key] if "moderation_jobs" not in sql]
            if old[key] != current[key]:
                raise SystemExit(f"Difference in {key}")
            print(f"{key}: {len(old[key])} identical")


if __name__ == "__main__":
    if sys.argv[1:] == ["--collect"]:
        collect()
    else:
        compare()
