"""Independent money/availability fixtures and prefix-only chart contracts."""
import copy
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from app.paper import PaperConflict, PaperStore, SLOTS
from app.indicators import daily_indicators


class RepositoryFixture:
    def __init__(self):
        days = ["2025-08-28", "2025-08-29", "2025-09-01", "2025-09-02"]
        self.minutes = []
        self.days = []
        for di, day in enumerate(days):
            base = 10 + di
            self.minutes.append({"date": day, "time": day + " 09:30:00", "open": base - .5,
                                 "high": base + .5, "low": base - .5, "close": base,
                                 "volume": 2, "amount": 2000, "source": "tick"})
            for si, slot in enumerate(SLOTS):
                price = round(base + si * .1, 2)
                self.minutes.append({"date": day, "time": day + " " + slot + ":00",
                                     "open": price, "high": price + .05, "low": price - .05,
                                     "close": price, "volume": 10, "amount": 1000, "source": "tick"})
            self.days.append({"date": day, "open": base - .5, "high": base + 99,
                              "low": base - 5, "close": base + 1.5, "volume": 99999,
                              "amount": 999999, "change": 1, "change_pct": 1, "turnover_pct": 3})

    def intraday(self, code):
        return {"code": code, "name": "测试", "rows": copy.deepcopy(self.minutes),
                "price_basis": "不复权", "warnings": ["2099-01-01未来机密警告"]}

    def daily(self, code):
        return {"code": code, "name": "测试", "rows": copy.deepcopy(self.days), "warnings": ["future"]}


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "paper.sqlite3"
        self.repo = RepositoryFixture()
        self.store = PaperStore(self.repo, self.path)
        self.counter = 0

    def tearDown(self):
        self.temp.cleanup()

    def request(self):
        self.counter += 1
        return "request_%08d" % self.counter

    def create(self, **extra):
        values = {"code": "002624", "start_time": "2025-09-01 10:00:00", "initial_cash": 100000}
        values.update(extra)
        return self.store.create(**values)

    def order(self, frame, side, quantity, **extra):
        return self.store.order(frame["id"], side, quantity, frame["version"], extra.get("request_id", self.request()))

    def advance(self, frame, action="step", steps=1):
        return self.store.control(frame["id"], action, frame["version"], self.request(), steps)

    def test_daily_current_candle_uses_only_current_visible_minute_prefix(self):
        frame = self.create()
        self.assertEqual(frame["time"], "2025-09-01 10:00:00")
        self.assertTrue(all(row["time"] <= frame["time"] for row in frame["minute"]["rows"]))
        self.assertTrue(all(row["date"] == frame["date"] for row in frame["minute"]["rows"]))
        self.assertEqual([row["time"][11:16] for row in frame["minute"]["rows"]], ["09:30", "09:45", "10:00"])
        self.assertEqual(frame["minute"]["visible_count"], 3)
        day = frame["daily"]["rows"][-1]
        self.assertEqual(day["date"], "2025-09-01")
        self.assertEqual({key: day[key] for key in ("open", "high", "low", "close", "volume", "amount")},
                         {"open": 11.5, "high": 12.5, "low": 11.5, "close": 12.1, "volume": 22, "amount": 4000})
        self.assertEqual(day["source"], "visible_minutes")
        self.assertEqual(day["as_of"], frame["time"])
        self.assertEqual(day["observed_bars"], 2)
        self.assertEqual(day["expected_bars"], 16)
        self.assertTrue(day["partial"])
        self.assertFalse(day["complete"])
        self.assertNotEqual(day["high"], self.repo.days[2]["high"])
        self.assertEqual(len(frame["daily"]["rows"]), 3)
        self.assertEqual(frame["day_progress"], {"date": "2025-09-01", "shown": 3, "total": 17,
                                               "first_time": "2025-09-01 09:30:00",
                                               "last_time": "2025-09-01 15:00:00", "completed": False})
        self.assertNotIn("2099-01-01", " ".join(frame["warnings"]))
        self.assertTrue(all(row["date"] < frame["date"] for row in frame["daily"]["rows"][:-1]))

    def test_mutating_future_source_values_cannot_change_initial_visible_charts(self):
        before = self.create()
        for row in self.repo.minutes:
            if row["time"] > before["time"]:
                for key in ("open", "high", "low", "close"):
                    row[key] *= 10
                row["volume"] *= 100
        for row in self.repo.days:
            if row["date"] >= before["date"]:
                for key in ("open", "high", "low", "close", "volume", "amount"):
                    row[key] *= 100
        after = self.create()
        for field in ("minute", "daily", "cash", "position", "equity", "current_price"):
            self.assertEqual(before[field], after[field])

    def test_cash_fifo_partial_sell_and_total_pnl_reconcile(self):
        frame = self.create(t_plus_one=False)
        frame = self.order(frame, "buy", 200)
        self.assertEqual(frame["cash"], 97580)
        frame = self.advance(frame)
        frame = self.order(frame, "buy", 100)
        self.assertEqual(frame["cash"], 96360)
        frame = self.advance(frame)
        self.assertEqual(frame["current_price"], 12.3)
        frame = self.order(frame, "sell", 100)
        self.assertEqual(frame["cash"], 97590)
        self.assertAlmostEqual(frame["position"]["average_cost"], 12.15)
        self.assertEqual(frame["position"]["quantity"], 200)
        self.assertEqual(frame["realized_pnl"], 20)
        self.assertEqual(frame["position"]["unrealized_pnl"], 30)
        self.assertEqual(frame["total_pnl"], 50)
        self.assertEqual(frame["equity"], 100050)
        self.assertEqual(frame["trades"][-1]["cash_after"], 97590)
        self.assertEqual(frame["realized_pnl"] + frame["position"]["unrealized_pnl"], frame["total_pnl"])

    def test_t_plus_one_same_day_rejects_then_next_observed_date_unlocks(self):
        frame = self.order(self.create(), "buy", 100)
        self.assertEqual(frame["position"]["available"], 0)
        with self.assertRaisesRegex(ValueError, "可卖数量不足"):
            self.order(frame, "sell", 100)
        self.assertEqual(self.store.get(frame["id"])["version"], frame["version"])
        frame = self.advance(frame, "next_day")
        self.assertEqual(frame["time"], "2025-09-02 09:30:00")
        self.assertEqual(frame["position"]["available"], 100)
        self.assertTrue(any("日期间隔" in value for value in frame["warnings"]))
        frame = self.order(frame, "sell", 100)
        self.assertEqual(frame["cash"], 100090)
        self.assertEqual(frame["position"]["quantity"], 0)
        self.assertEqual(frame["realized_pnl"], 90)
        self.assertIsNone(frame["position"]["average_cost"])

    def test_mixed_lots_only_prior_day_stock_available(self):
        frame = self.order(self.create(), "buy", 200)
        frame = self.advance(frame, "next_day")
        frame = self.order(frame, "buy", 100)
        self.assertEqual(frame["position"]["available"], 200)
        with self.assertRaises(ValueError):
            self.order(frame, "sell", 300)
        frame = self.order(frame, "sell", 200)
        self.assertEqual(frame["position"]["available"], 0)
        self.assertEqual(frame["position"]["quantity"], 100)

    def test_money_inputs_and_quantity_validation_leave_account_unchanged(self):
        for value in (True, None, "NaN", "Infinity", -1000, 999, 1e12, "1000.001"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.create(initial_cash=value)
        frame = self.create(initial_cash="1000.01")
        for value in (True, None, 0, -100, 1, 150, 100.0, "100", 10**100):
            with self.subTest(quantity=value), self.assertRaises(ValueError):
                self.order(frame, "buy", value)
        with self.assertRaisesRegex(ValueError, "资金不足"):
            self.order(frame, "buy", 100)
        with self.assertRaisesRegex(ValueError, "可卖数量不足"):
            self.order(frame, "sell", 100)
        after = self.store.get(frame["id"])
        self.assertEqual(after["version"], 0)
        self.assertEqual(after["cash"], 1000.01)
        self.assertEqual(after["trades"], [])

    def test_zero_volume_disables_trade_but_can_advance(self):
        next(row for row in self.repo.minutes if row["time"] == "2025-09-01 10:00:00")["volume"] = 0
        frame = self.create()
        self.assertFalse(frame["can_trade"])
        with self.assertRaisesRegex(ValueError, "成交量为零"):
            self.order(frame, "buy", 100)
        self.assertTrue(self.advance(frame)["can_trade"])

    def test_request_retry_is_idempotent_after_more_actions_and_payload_cannot_change(self):
        frame = self.create()
        key = self.request()
        bought = self.order(frame, "buy", 100, request_id=key)
        advanced = self.advance(bought)
        repeated = self.order(frame, "buy", 100, request_id=key)
        self.assertEqual(repeated, advanced)
        self.assertEqual(len(repeated["trades"]), 1)
        with self.assertRaises(PaperConflict):
            self.order(frame, "buy", 200, request_id=key)
        with self.assertRaises(PaperConflict):
            self.order(frame, "buy", 100)

    def test_concurrent_retries_and_competing_versions_never_double_spend(self):
        frame = self.create()
        with ThreadPoolExecutor(max_workers=4) as executor:
            values = list(executor.map(lambda _: self.store.order(frame["id"], "buy", 100, 0, "identical_12345678"), range(4)))
        self.assertEqual({value["version"] for value in values}, {1})
        self.assertEqual(len(self.store.get(frame["id"])["trades"]), 1)
        def operation(i):
            try:
                return self.store.order(frame["id"], "buy", 100, 1, "competing_%08d" % i)["version"]
            except PaperConflict:
                return "conflict"
        with ThreadPoolExecutor(max_workers=4) as executor:
            values = list(executor.map(operation, range(4)))
        self.assertEqual(values.count(2), 1)
        self.assertEqual(values.count("conflict"), 3)
        self.assertEqual(len(self.store.get(frame["id"])["trades"]), 2)

    def test_new_accounts_are_independent_and_persist_on_reopen(self):
        frame = self.order(self.create(), "buy", 100)
        other = self.create(code="000001")
        self.assertEqual(other["cash"], 100000)
        self.assertEqual(other["position"]["quantity"], 0)
        restored = PaperStore(self.repo, self.path)
        self.assertEqual(restored.get(frame["id"]), frame)
        records = restored.list_sessions()
        self.assertEqual(len(records), 2)
        self.assertEqual({value["id"] for value in records}, {frame["id"], other["id"]})
        self.assertEqual(next(value for value in records if value["id"] == frame["id"])["trade_count"], 1)

    def test_creation_retry_returns_existing_account_and_rejects_different_payload(self):
        first = self.create(request_id="creation_12345678")
        second = self.create(request_id="creation_12345678")
        self.assertEqual(first["id"], second["id"])
        with self.assertRaises(PaperConflict):
            self.create(request_id="creation_12345678", initial_cash=200000)
        self.assertEqual(len(self.store.list_sessions()), 1)

    def test_missing_slots_and_null_amount_are_not_invented_at_end(self):
        self.repo.minutes = [row for row in self.repo.minutes if row["time"] != "2025-09-02 10:00:00"]
        next(row for row in self.repo.minutes if row["time"] == "2025-09-02 09:45:00")["amount"] = None
        frame = self.create(start_time="2025-09-02 09:45:00")
        frame = self.advance(frame)
        self.assertEqual(frame["time"], "2025-09-02 10:15:00")
        self.assertTrue(any("缺失槽位" in warning for warning in frame["warnings"]))
        frame = self.advance(frame, steps=16)
        self.assertEqual(frame["time"], "2025-09-02 15:00:00")
        self.assertTrue(frame["day_progress"]["completed"])
        self.assertEqual(frame["day_progress"]["total"], 16)
        current_daily = frame["daily"]["rows"][-1]
        self.assertEqual(current_daily["date"], "2025-09-02")
        self.assertTrue(current_daily["partial"])
        self.assertFalse(current_daily["complete"])
        self.assertEqual(current_daily["observed_bars"], 15)
        self.assertIsNone(current_daily["amount"])
        self.assertIsNone(next(row for row in frame["minute"]["rows"] if row["time"].endswith("09:45:00"))["amount"])
        self.assertTrue(frame["available_end"])
        self.assertFalse(frame["can_advance"])
        self.assertFalse(frame["can_next_day"])
        with self.assertRaises(ValueError):
            self.advance(frame)

    def test_no_backwards_seek_or_fabricated_start(self):
        for time in ("2025-09-01 09:25:00", "2025-09-01 12:00:00", "2025-08-30 10:00:00", "2025-9-1 10:00:00", "bad"):
            with self.subTest(time=time), self.assertRaises(ValueError):
                self.create(start_time=time)
        frame = self.create()
        for action, step in (("seek", 1), ("reset", 1), ("step", -1), ("step", True), ("step", 17)):
            with self.subTest(action=action, step=step), self.assertRaises(ValueError):
                self.advance(frame, action, step)

    def test_snapshot_freezes_when_source_file_changed(self):
        source = Path(self.temp.name) / "source"
        source.mkdir()
        path = source / "002624_kline.json"
        path.write_text("original", encoding="utf-8")
        self.repo.settings = SimpleNamespace(history_dirs=[source], history_15m_dirs=[source])
        frame = self.order(self.create(), "buy", 100)
        path.write_text("changed source material", encoding="utf-8")
        current = self.store.get(frame["id"])
        self.assertTrue(current["source_changed"])
        self.assertFalse(current["can_advance"])
        self.assertFalse(current["can_trade"])
        self.assertEqual(current["position"], frame["position"])
        self.assertEqual(current["trades"], frame["trades"])
        with self.assertRaises(PaperConflict):
            self.advance(frame)
        with self.assertRaises(PaperConflict):
            self.order(frame, "buy", 100)

    def test_default_start_keeps_forward_space_and_ignores_nonregular_labels(self):
        extra = copy.deepcopy(self.repo.minutes[-1])
        extra["time"] = "2025-09-02 15:15:00"
        extra["high"] = 9999
        self.repo.minutes.append(extra)
        frame = self.create(start_time=None)
        self.assertEqual(frame["time"], "2025-08-28 09:30:00")
        self.assertTrue(frame["can_advance"])
        last = self.create(start_time="2025-09-02 15:00:00")
        self.assertTrue(last["available_end"])
        self.assertTrue(last["day_progress"]["completed"])
        self.assertEqual(last["daily"]["rows"][-1]["date"], "2025-09-02")
        self.assertTrue(last["daily"]["rows"][-1]["complete"])
        self.assertFalse(last["daily"]["rows"][-1]["partial"])

    def test_missing_daily_history_does_not_invent_reference_or_future(self):
        self.repo.days = []
        frame = self.create()
        self.assertEqual(len(frame["daily"]["rows"]), 1)
        self.assertEqual(frame["daily"]["rows"][0]["source"], "visible_minutes")
        self.assertIsNone(frame["daily"]["rows"][0]["change"])
        self.assertIsNone(frame["daily"]["rows"][0]["change_pct"])
        self.assertTrue(all(value == [None] for value in frame["daily"]["indicators"].values()))
        self.assertTrue(any("没有可用的此前日 K" in warning for warning in frame["warnings"]))

    def test_date_start_uses_real_first_stage_without_relabeling(self):
        auction = next(row for row in self.repo.minutes if row["time"] == "2025-09-01 09:30:00")
        auction["time"] = "2025-09-01 09:25:00"
        first = self.create(start_time=None, start_date="2025-09-01")
        self.assertEqual(first["time"], "2025-09-01 09:25:00")
        self.assertEqual(len(first["minute"]["rows"]), 1)
        self.assertEqual(first["day_progress"]["shown"], 1)
        self.assertEqual(first["daily"]["rows"][-1]["observed_bars"], 0)
        self.assertTrue(first["daily"]["rows"][-1]["partial"])
        self.assertEqual(first["daily"]["rows"][-1]["volume"], auction["volume"])
        second = self.advance(first)
        self.assertEqual(second["time"], "2025-09-01 09:45:00")
        third = self.advance(second)
        self.assertEqual(third["time"], "2025-09-01 10:00:00")
        self.assertEqual([row["time"][11:16] for row in third["minute"]["rows"]], ["09:25", "09:45", "10:00"])
        exact = self.create(start_time="2025-09-01 09:25:00")
        self.assertEqual(exact["current_price"], auction["close"])

    def test_first_stage_falls_back_to_available_0930_or_0945(self):
        first = self.create(start_time=None, start_date="2025-09-01")
        self.assertEqual(first["time"], "2025-09-01 09:30:00")
        self.assertTrue(first["can_trade"])
        bought = self.order(first, "buy", 100)
        self.assertEqual(bought["cash"], 98800)
        self.assertEqual(bought["trades"][0]["time"], first["time"])
        self.repo.minutes = [row for row in self.repo.minutes if row["time"] != "2025-09-02 09:30:00"]
        later = self.create(start_time=None, start_date="2025-09-02")
        self.assertEqual(later["time"], "2025-09-02 09:45:00")
        self.assertEqual(later["day_progress"]["total"], 16)
        self.assertEqual(len(later["minute"]["rows"]), 1)

    def test_start_date_validation_and_idempotency(self):
        for date in ("2025-08-30", "2025-9-1", "2025-02-30", "bad", 20250901):
            with self.subTest(date=date), self.assertRaises(ValueError):
                self.create(start_time=None, start_date=date)
        with self.assertRaisesRegex(ValueError, "不能同时指定"):
            self.create(start_date="2025-09-01")
        frame = self.create(start_time=None, start_date="2025-09-01", request_id="date_start_123456")
        retried = self.create(start_time=None, start_date="2025-09-01", request_id="date_start_123456")
        self.assertEqual(frame["id"], retried["id"])
        with self.assertRaises(PaperConflict):
            self.create(start_time=None, start_date="2025-09-02", request_id="date_start_123456")

    def test_last_stage_then_step_changes_day_and_reveals_finished_daily(self):
        frame = self.create(start_time="2025-09-01 14:45:00")
        closing = self.advance(frame)
        self.assertEqual(closing["time"], "2025-09-01 15:00:00")
        self.assertTrue(closing["day_progress"]["completed"])
        self.assertEqual(closing["daily"]["rows"][-1]["date"], "2025-09-01")
        self.assertTrue(closing["daily"]["rows"][-1]["complete"])
        self.assertNotEqual(closing["daily"]["rows"][-1]["high"], self.repo.days[2]["high"])
        tomorrow = self.advance(closing)
        self.assertEqual(tomorrow["time"], "2025-09-02 09:30:00")
        self.assertEqual(len(tomorrow["minute"]["rows"]), 1)
        self.assertEqual(tomorrow["day_progress"]["shown"], 1)
        self.assertEqual(tomorrow["daily"]["rows"][-2]["date"], "2025-09-01")
        self.assertEqual(tomorrow["daily"]["rows"][-2]["high"], self.repo.days[2]["high"])
        self.assertEqual(tomorrow["daily"]["rows"][-1]["date"], "2025-09-02")
        self.assertEqual(tomorrow["daily"]["rows"][-1]["observed_bars"], 0)
        self.assertTrue(tomorrow["daily"]["rows"][-1]["partial"])
        self.assertFalse(tomorrow["can_next_day"])
        skipped = self.advance(self.create(), "next_day")
        for key in ("time", "minute", "daily", "day_progress"):
            self.assertEqual(skipped[key], tomorrow[key])

    def test_today_indicators_warm_up_with_prior_prices_without_prior_rows(self):
        frame = self.create(start_time=None, start_date="2025-09-01")
        first_time = frame["time"]
        prior = sorted([row for row in self.repo.minutes if row["time"] < first_time], key=lambda row: row["time"])
        expected_ma5 = (sum(row["close"] for row in prior[-4:]) + frame["current_price"]) / 5
        self.assertEqual(len(frame["minute"]["rows"]), 1)
        self.assertAlmostEqual(frame["minute"]["indicators"]["ma5"][0], expected_ma5)
        self.assertTrue(all(len(values) == 1 for values in frame["minute"]["indicators"].values()))

    def test_daily_candle_and_indicators_update_with_each_visible_stage(self):
        self.repo.days.insert(0, {"date": "2025-08-26", "open": 9, "high": 9, "low": 9,
                                  "close": 9, "volume": 100, "amount": 90000})
        self.repo.days.insert(1, {"date": "2025-08-27", "open": 10, "high": 10, "low": 10,
                                  "close": 10, "volume": 100, "amount": 100000})
        # Make the next stage establish both extremes, with exact, independently
        # specified values. Its daily-source counterpart remains much larger.
        bar = next(row for row in self.repo.minutes if row["time"] == "2025-09-01 10:15:00")
        bar.update(open=12.1, high=13, low=11, close=12.2, volume=7, amount=700)
        frame = self.create()
        current = frame["daily"]["rows"][-1]
        self.assertEqual(current["volume"], 22)
        self.assertEqual(frame["daily"]["indicators"], daily_indicators(frame["daily"]["rows"]))
        self.assertAlmostEqual(frame["daily"]["indicators"]["ma5"][-1], (9 + 10 + 11.5 + 12.5 + 12.1) / 5)
        advanced = self.advance(frame)
        updated = advanced["daily"]["rows"][-1]
        self.assertEqual({key: updated[key] for key in ("open", "high", "low", "close", "volume", "amount")},
                         {"open": 11.5, "high": 13, "low": 11, "close": 12.2, "volume": 29, "amount": 4700})
        self.assertEqual(updated["as_of"], advanced["time"])
        self.assertEqual(updated["observed_bars"], 3)
        self.assertEqual(advanced["daily"]["rows"][:-1], frame["daily"]["rows"][:-1])
        self.assertEqual(advanced["daily"]["indicators"], daily_indicators(advanced["daily"]["rows"]))
        self.assertAlmostEqual(advanced["daily"]["indicators"]["ma5"][-1], (9 + 10 + 11.5 + 12.5 + 12.2) / 5)

    def test_actual_last_stage_is_not_complete_daily_without_1500(self):
        self.repo.minutes = [row for row in self.repo.minutes if row["time"] != "2025-09-02 15:00:00"]
        frame = self.create(start_time="2025-09-02 14:45:00")
        self.assertTrue(frame["day_progress"]["completed"])
        self.assertTrue(frame["available_end"])
        self.assertTrue(frame["daily"]["rows"][-1]["partial"])
        self.assertFalse(frame["daily"]["rows"][-1]["complete"])
        self.assertEqual(frame["daily"]["rows"][-1]["observed_bars"], 15)

    def legacy_account(self, frame, include_time, duplicate_auction=False):
        """Write the old on-disk split snapshot and regular-only cursor shape."""
        with self.store._connection() as connection:
            record = connection.execute("SELECT snapshot_id,state FROM paper_accounts WHERE id=?", (frame["id"],)).fetchone()
            state = json.loads(record["state"])
            snapshot = json.loads(connection.execute("SELECT data FROM paper_snapshots WHERE id=?", (record["snapshot_id"],)).fetchone()[0])
            snapshot.pop("format_version", None)
            snapshot["auctions"] = [row for row in snapshot["minute"] if row["time"][11:16] not in SLOTS]
            snapshot["minute"] = [row for row in snapshot["minute"] if row["time"][11:16] in SLOTS]
            if duplicate_auction:
                snapshot["auctions"].append(copy.deepcopy(snapshot["minute"][0]))
            state["cursor"] = next(i for i, row in enumerate(snapshot["minute"]) if row["time"] == frame["time"])
            if include_time:
                state["time"] = frame["time"]
            else:
                state.pop("time", None)
            connection.execute("UPDATE paper_snapshots SET data=? WHERE id=?", (json.dumps(snapshot), record["snapshot_id"]))
            connection.execute("UPDATE paper_accounts SET state=? WHERE id=?", (json.dumps(state), frame["id"]))
        return state

    def test_legacy_split_snapshot_restores_original_time_without_writing_or_duplicates(self):
        frame = self.create()
        before = self.legacy_account(frame, include_time=False, duplicate_auction=True)
        restored = self.store.get(frame["id"])
        self.assertEqual(restored, frame)
        with self.store._connection() as connection:
            after = json.loads(connection.execute("SELECT state FROM paper_accounts WHERE id=?", (frame["id"],)).fetchone()[0])
        self.assertEqual(before, after)
        advanced = self.advance(restored)
        self.assertEqual(advanced["time"], "2025-09-01 10:15:00")
        self.assertEqual(PaperStore(self.repo, self.path).get(frame["id"]), advanced)

    def test_legacy_split_snapshot_preserves_money_trades_and_next_day_progress(self):
        frame = self.order(self.create(), "buy", 100)
        self.legacy_account(frame, include_time=True)
        restored = PaperStore(self.repo, self.path).get(frame["id"])
        self.assertEqual(restored, frame)
        next_day = self.advance(restored, "next_day")
        self.assertEqual(next_day["time"], "2025-09-02 09:30:00")
        self.assertEqual(next_day["cash"], frame["cash"])
        self.assertEqual(next_day["trades"], frame["trades"])
        self.assertEqual(next_day["position"]["available"], 100)
        self.assertEqual(PaperStore(self.repo, self.path).get(frame["id"]), next_day)


if __name__ == "__main__":
    unittest.main()
