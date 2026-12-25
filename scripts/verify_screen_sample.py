"""Check daily MACD signal events against raw files and independent Decimal arithmetic.

Only the named stock is exposed to the scanner. All accounts and caches live
in a temporary directory; configured market source files are read-only.
"""
import argparse
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from app.config import load_settings
from app.data import Repository
from app.indicators import macd
from app.main import create_app
from scripts.verify_paper_sample import raw_daily, raw_minutes


class SingleStockRepository(Repository):
    """Use production file parsing but never enumerate the whole market."""

    def catalog(self):
        return [{"code": "002624", "name": "002624"}]


def decimal_ema(numbers, length):
    if len(numbers) < length:
        return [None] * len(numbers)
    answer = [None] * (length - 1)
    value = sum(numbers[:length]) / Decimal(length)
    answer.append(value)
    for number in numbers[length:]:
        value = (number * 2 + value * (length - 1)) / (length + 1)
        answer.append(value)
    return answer


def independent_macd(prices):
    with localcontext() as context:
        context.prec = 40
        values = [Decimal(str(value)) for value in prices]
        fast, slow = decimal_ema(values, 12), decimal_ema(values, 26)
        dif = [left - right if right is not None else None for left, right in zip(fast, slow)]
        dea = [None] * min(25, len(prices)) + decimal_ema(dif[25:], 9)
        hist = [(left - right) * 2 if right is not None else None for left, right in zip(dif, dea)]
        crossings = [index for index in range(34, len(values))
                     if dif[index - 1] <= dea[index - 1] and dif[index] > dea[index]]
    return {"dif": dif, "dea": dea, "hist": hist, "crossings": crossings}


def checked(response):
    assert response.status_code == 200, (response.status_code, response.text[:1000])
    return response.json()


def wait_job(client, job_id):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = checked(client.get("/api/paper/screens/" + job_id))
        if job["status"] in ("completed", "failed", "cancelled"):
            assert job["status"] == "completed", job
            return job
        time.sleep(.01)
    raise AssertionError("Single-stock screen timed out")


def verify_case(client, frame, daily, lookback):
    stamps = [stamp for stamp in sorted(daily) if stamp < frame["date"]]
    cutoff, window_start = stamps[-1], stamps[-lookback]
    prices = [daily[stamp]["close"] for stamp in stamps]
    expected = independent_macd(prices)
    calculated = macd(prices)
    maximum_error = 0.0
    for field in ("dif", "dea", "hist"):
        assert len(calculated[field]) == len(expected[field])
        for left, right in zip(calculated[field], expected[field]):
            if right is None:
                assert left is None
            else:
                error = abs(left - float(right))
                maximum_error = max(error, maximum_error)
                assert error < 1e-9, (field, left, right)
    recent = [index for index in expected["crossings"] if index >= len(stamps) - lookback]
    job = checked(client.post("/api/paper/screens", json={"account_id": frame["id"],
                                                           "period": "d", "lookback": lookback}))
    job = wait_job(client, job["id"])
    assert job["as_of"] == frame["time"]
    assert job["daily_as_of"] == cutoff and job["window_start"] == window_start
    assert job["total"] == job["scanned"] == 1 and job["skipped"] == 0, job
    assert job["matched"] == len(job["results"]) == len(recent), job
    assert job["matched_stocks"] == int(bool(recent))
    for result, index in zip(job["results"], recent):
        assert result["code"] == "002624"
        assert result["signal_id"] == "002624_d_" + stamps[index].replace("-", "")
        assert result["signal_time"] == stamps[index] + " 15:00:00"
        assert result["date"] == stamps[index] and result["period"] == "d"
        assert result["close"] == float(prices[index])
        assert "latest_time" not in result and "bars_ago" not in result
        for field in ("dif", "dea", "hist"):
            assert abs(result[field] - float(expected[field][index])) < 1e-9
    return {"as_of": frame["time"], "period": "d", "lookback": lookback,
            "window_start": window_start, "data_cutoff": cutoff, "visible_history_bars": len(stamps),
            "latest_close": float(prices[-1]), "independent_dif": float(expected["dif"][-1]),
            "independent_dea": float(expected["dea"][-1]),
            "independent_hist": float(expected["hist"][-1]),
            "latest_cross_before_cutoff": stamps[expected["crossings"][-1]] if expected["crossings"] else None,
            "expected_events": len(recent), "actual_results": job["results"],
            "maximum_indicator_error": maximum_error, "scanned": job["scanned"]}, job


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/screen-sample-verification.json")
    arguments = parser.parse_args()
    settings = load_settings(arguments.config)
    code, baseline_time = "002624", "2025-09-01 10:00:00"
    minute, _ = raw_minutes(settings, code)
    daily = raw_daily(settings, code)
    source_stats = []
    for directory in settings.history_dirs + settings.history_15m_dirs:
        path = directory / (code + "_kline.json")
        if path.exists():
            stat = path.stat()
            source_stats.append({"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    assert baseline_time in minute
    # Find a real daily cross and a later cutoff after its subsequent death
    # cross. The same historical event must survive both screens unchanged.
    days = [stamp for stamp in sorted(daily) if stamp < baseline_time[:10]]
    daily_macd = independent_macd([daily[stamp]["close"] for stamp in days])
    all_days = sorted(daily)
    daily_match_time, after_death_time, selected_signal = None, None, None
    for index in reversed(daily_macd["crossings"]):
        following_day = all_days[all_days.index(days[index]) + 1]
        proposed = following_day + " 10:00:00"
        if proposed not in minute or days[index] + " 15:00:00" not in minute:
            continue
        for later in range(index + 1, min(index + 20, len(days))):
            if daily_macd["dif"][later] >= daily_macd["dea"][later]:
                continue
            after = all_days[all_days.index(days[later]) + 1] + " 10:00:00"
            if after in minute:
                daily_match_time, after_death_time = proposed, after
                selected_signal = "002624_d_" + days[index].replace("-", "")
                break
        if after_death_time is not None:
            break
    assert daily_match_time is not None and after_death_time is not None

    with tempfile.TemporaryDirectory(prefix="stock-screen-verify-") as temporary:
        isolated = replace(settings, paper_db=Path(temporary) / "paper.sqlite3", cache_dir=Path(temporary) / "cache")
        repository = SingleStockRepository(isolated)
        with TestClient(create_app(isolated, repository=repository)) as client:
            frames = {}
            for stamp in dict.fromkeys((baseline_time, daily_match_time, after_death_time)):
                frames[stamp] = checked(client.post("/api/paper/accounts", json={"code": code,
                    "start_time": stamp, "initial_cash": 100000, "t_plus_one": True}))
            reports = []
            for lookback in (1, 20):
                case, _ = verify_case(client, frames[baseline_time], daily, lookback)
                reports.append(case)
            cross_case, cross_job = verify_case(client, frames[daily_match_time], daily, 1)
            later_case, later_job = verify_case(client, frames[after_death_time], daily, 20)
            reports.extend((cross_case, later_case))
            original = next(hit for hit in cross_job["results"] if hit["signal_id"] == selected_signal)
            retained = next(hit for hit in later_job["results"] if hit["signal_id"] == selected_signal)
            assert original == retained
            assert later_case["independent_dif"] < later_case["independent_dea"]
            assert later_job["matched"] >= 1
            frame = frames[after_death_time]
            opened = checked(client.post("/api/paper/accounts/" + frame["id"] + "/signals", json={
                "expected_version": frame["version"], "request_id": "verify-open-signal-0001",
                "job_id": later_job["id"], "signal_id": selected_signal}))
            assert opened["time"] == original["signal_time"]
            assert opened["signal"] == {**original, "job_id": later_job["id"]}
            final_daily = opened["daily"]["rows"][-1]
            assert final_daily["source"] == "daily_signal_close"
            assert final_daily["close"] == original["close"]
            assert final_daily["complete"] and not final_daily["partial"]
            for key in ("open", "high", "low", "close"):
                assert final_daily[key] == daily[original["date"]][key]
            assert all(row["date"] <= original["date"] for row in opened["daily"]["rows"])
            assert all(row["date"] == original["date"] and row["time"] <= original["signal_time"]
                       for row in opened["minute"]["rows"])
            rejected = client.post("/api/paper/screens", json={"account_id": frame["id"], "period": "15m"})
            assert rejected.status_code == 422
            for frame in frames.values():
                after = checked(client.get("/api/paper/accounts/" + frame["id"]))
                assert after == frame, "Screening must not change replay accounts"
    for item in source_stats:
        stat = Path(item["path"]).stat()
        assert stat.st_size == item["size"] and stat.st_mtime_ns == item["mtime_ns"]
    report = {"verified_utc": datetime.now(timezone.utc).isoformat(), "code": code,
              "cases": reports, "checks": {"raw_source_independent_decimal_macd": True,
              "all_dif_dea_hist_values_within_1e_minus_9": True,
              "signal_events_use_only_their_own_daily_candle": True,
              "historical_event_survives_later_death_cross_unchanged": True,
              "daily_excludes_current_dynamic_day": True, "minute_macd_is_rejected": True,
              "signal_open_daily_uses_official_daily_close": True,
              "signal_charts_cut_off_at_signal_close": True,
              "server_derives_cutoff_from_account": True, "only_one_stock_scanned_per_job": True,
              "accounts_unchanged_by_screening": True, "source_file_stats_unchanged": True,
              "temporary_ledger_and_cache_only": True}, "signal_open": {
              "signal_id": selected_signal, "signal_time": opened["time"],
              "daily_close": final_daily["close"], "minute_fill_price": opened["current_price"]},
              "source_files": source_stats}
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    arguments.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"output": str(arguments.output), "cases": len(reports),
                      "daily_match_time": daily_match_time, "after_death_time": after_death_time,
                      "maximum_indicator_error": max(item["maximum_indicator_error"] for item in reports),
                      "all_checks_passed": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
