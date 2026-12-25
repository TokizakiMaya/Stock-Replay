"""Read-only real-data acceptance: run with the project virtualenv Python."""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings
from app.data import Repository
from app.replay import ReplaySession


def main():
    repository = Repository(load_settings())
    started = time.perf_counter()
    daily = repository.daily("002624")
    daily_seconds = time.perf_counter() - started
    started = time.perf_counter()
    ticks = repository.ticks("002624", "2025-09-01")
    ticks_seconds = time.perf_counter() - started
    session = ReplaySession("002624", "2025-09-01", daily["name"], ticks["ticks"], daily["rows"])
    initial = session.frame()
    assert initial["points"] == [] and initial["comparison"] is None
    started = time.perf_counter()
    ended = session.control("end")
    frame_seconds = time.perf_counter() - started
    summary = ended["summary"]
    assert ended["total"] == 4644, ended["total"]
    assert summary["volume"] == 624113, summary
    assert [summary[key] for key in ("open", "high", "low", "close")] == [16.7, 16.7, 16.08, 16.28], summary
    assert summary["amount"] == 1017177821, summary
    assert ended["comparison"]["historical"]["low"] == 16.06
    assert sum(row["volume"] for row in ended["minutes"]) == 624113
    mid = session.control("seek", "10:15:00")
    assert mid["comparison"] is None
    assert all(point["time"] <= "10:15:00" for point in mid["points"])
    session.control("end")
    again = session.control("seek", "10:15:00")
    for key in ("summary", "points", "minutes", "trades", "time", "cursor"):
        assert mid[key] == again[key], key
    started = time.perf_counter()
    repository.ticks("002624", "2025-09-01")
    cached_seconds = time.perf_counter() - started
    print(json.dumps({"sample": "002624/2025-09-01", "daily_rows": len(daily["rows"]),
                      "ticks": ended["total"], "summary": summary,
                      "differences": ended["comparison"]["differences"],
                      "seconds": {"daily": round(daily_seconds, 4), "ticks_cold": round(ticks_seconds, 4),
                                  "ticks_cached": round(cached_seconds, 4), "full_frame": round(frame_seconds, 4)},
                      "seek_consistent": True}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
