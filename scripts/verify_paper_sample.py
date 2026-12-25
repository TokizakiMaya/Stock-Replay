"""Verify the paper HTTP flow against raw local 15m JSON, using a temporary ledger."""
import argparse
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import create_app


SLOTS = ("09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
         "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00")
STAGES = ("09:25", "09:30") + SLOTS


def raw_minutes(settings, code):
    merged, fingerprints = {}, []
    for directory in settings.history_15m_dirs:
        path = directory / (code + "_kline.json")
        if not path.is_file():
            continue
        stat = path.stat()
        fingerprints.append({"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        unit = document["volume_unit"]
        assert unit in ("share", "hand")
        for row in document["data"]:
            merged[row["time"]] = {**row,
                "volume": Decimal(str(row["volume"])) / (100 if unit == "share" else 1),
                "amount": None if row.get("amount") is None else Decimal(str(row["amount"]))}
    return merged, fingerprints


def raw_daily(settings, code):
    merged = {}
    for directory in settings.history_dirs:
        path = directory / (code + "_kline.json")
        if path.is_file():
            for row in json.loads(path.read_text(encoding="utf-8-sig"))["data"]:
                day = str(row["day"])
                day = day[:4] + "-" + day[4:6] + "-" + day[6:] if len(day) == 8 else day
                merged[day] = row
    return merged


def verify_prefix(frame, raw, daily):
    cursor = frame["time"]
    day = cursor[:10]
    visible = [row for stamp, row in sorted(raw.items()) if stamp[:10] == day and stamp <= cursor
               and stamp[11:16] in STAGES]
    full_day = [stamp for stamp in sorted(raw) if stamp[:10] == day and stamp[11:16] in STAGES]
    assert [row["time"] for row in frame["minute"]["rows"]] == [row["time"] for row in visible]
    assert all(row["date"] == day and row["time"] <= cursor for row in frame["minute"]["rows"])
    assert all(row["date"] < day for row in frame["daily"]["rows"][:-1])
    all_previous_dates = [date for date in sorted(daily) if date < day]
    expected_daily = all_previous_dates[-259:]
    assert [row["date"] for row in frame["daily"]["rows"]] == expected_daily + [day]
    for row in frame["minute"]["rows"]:
        expected = raw[row["time"]]
        for key in ("open", "high", "low", "close"):
            assert abs(row[key] - expected[key]) < 1e-9, (row["time"], key)
        assert abs(row["volume"] - float(expected["volume"])) < 1e-7
    for row in frame["daily"]["rows"][:-1]:
        for key in ("open", "high", "low", "close"):
            assert abs(row[key] - daily[row["date"]][key]) < 1e-9, (row["date"], key)
    aggregate = {"date": day, "open": visible[0]["open"], "high": max(row["high"] for row in visible),
                 "low": min(row["low"] for row in visible), "close": visible[-1]["close"],
                 "volume": float(sum(row["volume"] for row in visible)),
                 "amount": float(sum(row["amount"] for row in visible)) if all(row["amount"] is not None for row in visible) else None}
    current = frame["daily"]["rows"][-1]
    assert current["date"] == day and current["source"] == "visible_minutes" and current["as_of"] == cursor
    for key, expected in aggregate.items():
        if key == "date" or expected is None:
            assert current[key] == expected, (key, current[key], expected)
        else:
            assert abs(current[key] - expected) < 1e-7, (key, current[key], expected)
    observed_regular = {row["time"][11:16] for row in visible if row["time"][11:16] in SLOTS}
    complete = cursor[11:16] == "15:00" and observed_regular == set(SLOTS)
    assert current["complete"] == complete and current["partial"] != complete
    historical_closes = [Decimal(str(daily[date]["close"])) for date in all_previous_dates]
    closes = historical_closes + [Decimal(str(aggregate["close"]))]
    for period in (5, 10, 20, 30):
        expected = float(sum(closes[-period:]) / period) if len(closes) >= period else None
        actual = frame["daily"]["indicators"]["ma" + str(period)][-1]
        assert actual is None if expected is None else abs(actual - expected) < 1e-8
    progress = frame["day_progress"]
    assert progress["date"] == day
    assert progress["shown"] == len(visible) and progress["total"] == len(full_day)
    assert progress["first_time"] == full_day[0] and progress["last_time"] == full_day[-1]
    assert progress["completed"] == (cursor == full_day[-1])
    for chart in ("minute", "daily"):
        assert all(len(series) == len(frame[chart]["rows"]) for series in frame[chart]["indicators"].values())
    return {"minute_times": [row["time"] for row in frame["minute"]["rows"]],
            "latest_historical_daily_date": expected_daily[-1] if expected_daily else None,
            "dynamic_daily": aggregate, "daily_ma5": frame["daily"]["indicators"]["ma5"][-1],
            "day_progress": progress}


def checked(response, status=200):
    assert response.status_code == status, (response.status_code, response.text[:1000])
    return response.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/paper-sample-verification.json")
    args = parser.parse_args()
    settings = load_settings(args.config)
    code, start = "002624", "2025-09-01 10:00:00"
    raw, fingerprints = raw_minutes(settings, code)
    daily = raw_daily(settings, code)
    assert start in raw, "Expected validation sample is absent from configured sources"
    next_day_time = min(stamp for stamp in raw if stamp[:10] > start[:10] and stamp[11:16] in STAGES)
    quantity, initial_cash = 100, Decimal("100000")
    buy_price, sell_price = Decimal(str(raw[start]["close"])), Decimal(str(raw[next_day_time]["close"]))

    with tempfile.TemporaryDirectory(prefix="stock-paper-verify-") as temporary:
        isolated = replace(settings, paper_db=Path(temporary) / "paper.sqlite3", cache_dir=Path(temporary) / "cache")
        with TestClient(create_app(isolated)) as client:
            date_first = checked(client.post("/api/paper/accounts", json={"code": code, "start_date": start[:10],
                "initial_cash": float(initial_cash), "t_plus_one": True, "request_id": "sample-create-0001"}))
            assert date_first["time"] == min(stamp for stamp in raw if stamp[:10] == start[:10] and stamp[11:16] in STAGES)
            first_stage = verify_prefix(date_first, raw, daily)
            opening_stages = [first_stage]
            initial = date_first
            stage_index = 0
            while initial["time"] < start:
                initial = checked(client.post("/api/paper/accounts/" + initial["id"] + "/advance", json={
                    "action": "step", "steps": 1, "expected_version": initial["version"],
                    "request_id": "sample-stage-" + str(stage_index)}))
                opening_stages.append(verify_prefix(initial, raw, daily))
                stage_index += 1
            assert initial["time"] == start
            initial_prefix = verify_prefix(initial, raw, daily)
            path = "/api/paper/accounts/" + initial["id"]
            payload = {"side": "buy", "quantity": quantity, "expected_version": initial["version"],
                       "request_id": "sample-buy-0001"}
            bought = checked(client.post(path + "/orders", json=payload))
            duplicate = checked(client.post(path + "/orders", json=payload))
            assert duplicate["version"] == bought["version"] and duplicate["cash"] == bought["cash"]
            assert len(duplicate["trades"]) == 1
            assert bought["cash"] == float(initial_cash - buy_price * quantity)
            assert bought["position"]["quantity"] == quantity and bought["position"]["available"] == 0
            rejected = checked(client.post(path + "/orders", json={"side": "sell", "quantity": quantity,
                "expected_version": bought["version"], "request_id": "sample-sell-same-day"}), 400)
            after_rejection = checked(client.get(path))
            assert after_rejection["cash"] == bought["cash"] and after_rejection["version"] == bought["version"]
            advanced = checked(client.post(path + "/advance", json={"action": "next_day", "steps": 1,
                "expected_version": bought["version"], "request_id": "sample-next-day-0001"}))
            assert advanced["time"] == next_day_time and advanced["position"]["available"] == quantity
            next_prefix = verify_prefix(advanced, raw, daily)
            assert advanced["daily"]["rows"][-2]["date"] == start[:10]
            assert advanced["daily"]["rows"][-1]["date"] == next_day_time[:10]
            sold = checked(client.post(path + "/orders", json={"side": "sell", "quantity": quantity,
                "expected_version": advanced["version"], "request_id": "sample-sell-next-day"}))
            profit = (sell_price - buy_price) * quantity
            assert sold["cash"] == float(initial_cash + profit)
            assert sold["equity"] == sold["cash"]
            assert sold["realized_pnl"] == float(profit) == sold["total_pnl"]
            assert sold["position"]["quantity"] == 0 and len(sold["trades"]) == 2

            # Independently exercise the automatic last-stage -> next-date path,
            # preserving both the original 09:30 label and the following 09:45.
            tail = checked(client.post("/api/paper/accounts", json={"code": code,
                "start_time": start[:10] + " 15:00:00", "initial_cash": float(initial_cash),
                "t_plus_one": True, "request_id": "sample-boundary-0001"}))
            verify_prefix(tail, raw, daily)
            assert tail["day_progress"]["completed"]
            assert all(row["date"] < start[:10] for row in tail["daily"]["rows"][:-1])
            assert tail["daily"]["rows"][-1]["date"] == start[:10]
            assert tail["daily"]["rows"][-1]["complete"]
            tail_path = "/api/paper/accounts/" + tail["id"]
            flipped = checked(client.post(tail_path + "/advance", json={"action": "step", "steps": 1,
                "expected_version": tail["version"], "request_id": "sample-boundary-flip"}))
            assert flipped["time"] == next_day_time
            verify_prefix(flipped, raw, daily)
            second = checked(client.post(tail_path + "/advance", json={"action": "step", "steps": 1,
                "expected_version": flipped["version"], "request_id": "sample-second-stage"}))
            following_prefix = verify_prefix(second, raw, daily)
            assert second["time"] == "2025-09-02 09:45:00" and second["current_price"] == 16.27

        with TestClient(create_app(isolated)) as reopened:
            restored = checked(reopened.get(path))
            for key in ("id", "version", "time", "cash", "equity", "position", "trades", "realized_pnl", "total_pnl"):
                assert restored[key] == sold[key], key
            assert not restored["source_changed"]
            assert len(checked(reopened.get("/api/paper/accounts"))["accounts"]) == 2

    for signature in fingerprints:
        current = Path(signature["path"]).stat()
        assert current.st_size == signature["size"] and current.st_mtime_ns == signature["mtime_ns"]
    report = {"verified_utc": datetime.now(timezone.utc).isoformat(), "code": code,
              "initial_time": start, "next_day_time": next_day_time,
              "buy_price": float(buy_price), "sell_price": float(sell_price), "quantity": quantity,
              "initial_cash": float(initial_cash), "final_cash": sold["cash"], "realized_pnl": sold["realized_pnl"],
              "initial_date_stage": first_stage, "buy_stage_prefix": initial_prefix,
              "opening_stage_daily_changes": opening_stages,
              "next_day_first_stage": next_prefix, "next_day_second_stage": following_prefix,
              "same_day_sell_rejection": rejected["detail"],
              "checks": {"source_prices_independently_verified": True, "historical_daily_only_before_current_date": True,
                         "current_daily_ohlcv_uses_visible_stages_only": True,
                         "daily_ma5_10_20_30_independently_verified": True,
                         "minutes_only_current_date_prefix": True, "original_auction_labels": True,
                         "start_date_uses_first_actual_stage": True, "last_stage_step_changes_date": True,
                         "prior_daily_revealed_after_date_change": True, "day_progress_counts": True,
                         "no_future_chart_rows": True, "order_retry_idempotent": True, "t_plus_one": True,
                         "rejected_order_does_not_mutate": True, "reopen_preserves_ledger": True,
                         "input_file_stats_unchanged": True, "temporary_ledger_only": True},
              "source_files": fingerprints}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "buy_price": float(buy_price), "sell_price": float(sell_price),
                      "final_cash": sold["cash"], "realized_pnl": sold["realized_pnl"], "all_checks_passed": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
