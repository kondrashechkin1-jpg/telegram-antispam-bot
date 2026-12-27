"""Offline author-violation metrics. The corpus informed policy design, not a holdout."""
from datetime import datetime

from evaluation.quality import baseline, message
from moderation.heuristics import assess, fallback


def main():
    rows = baseline()
    for row in rows:
        msg = message(row)
        _, obvious, old, _ = assess(msg, msg.text, {"joined_at": None, "message_count": 2}, datetime)
        row["backup"] = fallback(msg, msg.text, old, obvious, row["heuristic"] == "violation", True)
    for category in ["all", *sorted({r["category"] for r in rows})]:
        sample = [r for r in rows if category == "all" or r["category"] == category]
        for mode in ("heuristic", "backup"):
            predicted = {r["id"] for r in sample if r[mode] in (True, "violation")}
            expected = {r["id"] for r in sample if r["expected"] == "violation"}
            print(category, mode, "TP", len(predicted & expected), "FP", len(predicted - expected),
                  "FN", len(expected - predicted))


if __name__ == "__main__":
    main()
