"""HTTP integration tests for durable paper accounts and chart time boundaries."""
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.main import create_app


SLOTS = ("09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
         "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00")


class PaperApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.history = self.root / "history"
        self.minutes = self.root / "minutes"
        self.ticks = self.root / "ticks"
        for path in (self.history, self.minutes, self.ticks):
            path.mkdir()
        self.settings = Settings(history_dirs=[self.history], history_15m_dirs=[self.minutes],
                                 tick_root=self.ticks, cache_dir=self.root / "cache",
                                 paper_db=self.root / "ledger" / "paper.sqlite3", kline_update_dir=self.root / "updates")
        self.bars = []
        daily = [{"day": 20250829, "open": 9, "high": 9, "low": 9, "close": 9,
                  "volume": 100, "amount_wan": .09, "change": 0}]
        for date, price in (("2025-09-01", 10), ("2025-09-02", 12), ("2025-09-03", 11)):
            self.bars.append({"time": date + " 09:30:00", "open": price - .2,
                              "high": price - .2, "low": price - .2, "close": price - .2,
                              "volume": 10000, "amount": (price - .2) * 10000, "source": "tick"})
            for slot in SLOTS:
                high = 99 if date == "2025-09-01" and slot == "15:00" else price + .1
                self.bars.append({"time": date + " " + slot + ":00", "open": price,
                                  "high": high, "low": price - .1, "close": price,
                                  "volume": 20000, "amount": price * 20000, "source": "tick"})
            daily.append({"day": int(date.replace("-", "")), "open": price - .2,
                          "high": 99 if date == "2025-09-01" else price + .1,
                          "low": price - .2, "close": price, "volume": 3300,
                          "amount_wan": 0, "change": 1})
        self.minute_path = self.minutes / "002624_kline.json"
        self.write_minutes()
        (self.history / "002624_kline.json").write_text(json.dumps({"code": "002624", "name": "测试",
                                                                    "data": daily}), encoding="utf-8")
        self.app = create_app(self.settings)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.app.state.screen_service.close()
        self.client.app.state.screen_service.close()
        self.client.close()
        self.temp.cleanup()

    def write_minutes(self):
        self.minute_path.write_text(json.dumps({"code": "002624", "name": "测试", "period": "15m",
            "volume_unit": "share", "amount_unit": "yuan", "adjust": "none", "data": self.bars}), encoding="utf-8")

    def create(self, **overrides):
        payload = {"code": "002624", "start_time": "2025-09-01 10:00:00", "initial_cash": 10000,
                   "t_plus_one": True, **overrides}
        if "start_date" in overrides and "start_time" not in overrides:
            payload.pop("start_time")
        response = self.client.post("/api/paper/accounts", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def order(self, frame, side, quantity=100, request_id="order-0001", **overrides):
        return self.client.post("/api/paper/accounts/{}/orders".format(frame["id"]), json={
            "side": side, "quantity": quantity, "expected_version": frame["version"],
            "request_id": request_id, **overrides})

    def advance(self, frame, action="next_day", **overrides):
        return self.client.post("/api/paper/accounts/{}/advance".format(frame["id"]), json={
            "action": action, "steps": 1, "expected_version": frame["version"],
            "request_id": "advance-0001", **overrides})

    def add_stock(self, code, missing_times=(), missing_dates=()):
        minute = json.loads(self.minute_path.read_text(encoding="utf-8"))
        minute.update(code=code, name="测试" + code)
        minute["data"] = [row for row in minute["data"] if row["time"] not in missing_times]
        (self.minutes / (code + "_kline.json")).write_text(json.dumps(minute), encoding="utf-8")
        daily = json.loads((self.history / "002624_kline.json").read_text(encoding="utf-8"))
        daily.update(code=code, name="测试" + code)
        daily["data"] = [row for row in daily["data"] if row["day"] not in missing_dates]
        (self.history / (code + "_kline.json")).write_text(json.dumps(daily), encoding="utf-8")

    def switch(self, frame, **overrides):
        return self.client.post("/api/paper/accounts/{}/switch".format(frame["id"]), json={
            "expected_version": frame["version"], "request_id": "switch-stock-0001", **overrides})

    def seed_screen_samples(self):
        """Place a crossover exactly at each cutoff and a stale neighbor."""
        days, current = [], date(2025, 8, 29)
        while len(days) < 40:
            if current.weekday() < 5:
                days.append(current)
            current -= timedelta(days=1)
        daily = []
        for index, day in enumerate(reversed(days)):
            price = 20 if index == 39 else 10
            daily.append({"day": int(day.strftime("%Y%m%d")), "open": price, "high": price,
                          "low": price, "close": price, "volume": 100, "amount_wan": .1})
        # A future daily close must not alter the latest completed day's signal.
        daily.extend({"day": day, "open": .1, "high": .1, "low": .1, "close": .1,
                      "volume": 100, "amount_wan": .1} for day in (20250901, 20250902, 20250903))
        (self.history / "002624_kline.json").write_text(json.dumps({"code": "002624", "name": "测试",
                                                                    "data": daily}), encoding="utf-8")
        self.bars = []
        for day in ("2025-08-27", "2025-08-28", "2025-08-29", "2025-09-01", "2025-09-02"):
            for slot in ("09:30",) + SLOTS:
                price = 10
                if slot == "09:30":
                    price = 5000  # Auction outliers are excluded from screening.
                elif day == "2025-09-01" and slot == "10:00":
                    price = 20
                elif day > "2025-09-01" or (day == "2025-09-01" and slot > "10:00"):
                    price = .1
                self.bars.append({"time": day + " " + slot + ":00", "open": price, "high": price,
                                  "low": price, "close": price, "volume": 20000,
                                  "amount": price * 20000, "source": "tick"})
        self.write_minutes()
        self.add_stock("002625", missing_times=("2025-09-01 10:00:00",), missing_dates=(20250829,))

    def wait_screen(self, job_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            response = self.client.get("/api/paper/screens/" + job_id)
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()
            if job["status"] in ("completed", "cancelled", "failed"):
                return job
            time.sleep(.01)
        self.fail("Screen job did not finish within 10 seconds")

    def screen(self, frame, lookback=20):
        response = self.client.post("/api/paper/screens", json={"account_id": frame["id"],
            "period": "d", "lookback": lookback})
        self.assertEqual(response.status_code, 200, response.text)
        job = self.wait_screen(response.json()["id"])
        self.assertEqual(job["status"], "completed", job)
        return job

    def seed_signal_samples(self):
        """Two crosses within the last 20 dates, followed by a death cross.

        Official daily candles deliberately disagree with their minute bars.
        The second stock lacks the last historical day and first signal close.
        """
        days, current = [], date(2025, 8, 29)
        while len(days) < 80:
            if current.weekday() < 5:
                days.append(current)
            current -= timedelta(days=1)
        self.signal_days = list(reversed(days))
        self.signal_dates = [self.signal_days[index].isoformat() for index in (62, 75)]
        daily = []
        for index, day in enumerate(self.signal_days):
            price = 10 if index < 62 else 40 if index == 62 else 100 if index == 75 else 1
            daily.append({"day": int(day.strftime("%Y%m%d")), "open": price, "high": price,
                "low": price, "close": price, "volume": 100, "amount_wan": price})
        daily.extend({"day": day, "open": 9999, "high": 9999, "low": 9999,
            "close": 9999, "volume": 100, "amount_wan": 9999} for day in (20250901, 20250902))
        (self.history / "002624_kline.json").write_text(json.dumps({"code": "002624", "name": "测试",
            "data": daily}), encoding="utf-8")
        self.bars = []
        for day in [value.isoformat() for value in self.signal_days] + ["2025-09-01", "2025-09-02"]:
            for slot in ("09:30",) + SLOTS:
                self.bars.append({"time": day + " " + slot + ":00", "open": 10,
                    "high": 10, "low": 10, "close": 10, "volume": 10000, "amount": 100000, "source": "tick"})
        self.write_minutes()
        self.add_stock("002625", missing_dates=(20250829,),
                       missing_times=(self.signal_dates[0] + " 15:00:00",))

    def signal(self, frame, job, **overrides):
        return self.client.post("/api/paper/accounts/{}/signals".format(frame["id"]), json={
            "expected_version": frame["version"], "request_id": "signal-navigation-0001",
            "job_id": job["id"], **overrides})

    def test_minute_today_prefix_and_dynamic_daily_candle_have_no_future_prices(self):
        frame = self.create()
        self.assertEqual(frame["time"], "2025-09-01 10:00:00")
        self.assertEqual(frame["current_price"], 10)
        self.assertEqual([row["time"] for row in frame["minute"]["rows"]], [
            "2025-09-01 09:30:00", "2025-09-01 09:45:00", "2025-09-01 10:00:00"])
        self.assertTrue(all(row["date"] == "2025-09-01" for row in frame["minute"]["rows"]))
        self.assertEqual([row["date"] for row in frame["daily"]["rows"]], ["2025-08-29", "2025-09-01"])
        current = frame["daily"]["rows"][-1]
        self.assertEqual(current["open"], 9.8)
        self.assertEqual(current["high"], 10.1)
        self.assertEqual(current["low"], 9.8)
        self.assertEqual(current["close"], 10)
        self.assertEqual(current["volume"], 500)
        self.assertEqual(current["amount"], 498000)
        self.assertEqual(current["as_of"], frame["time"])
        self.assertTrue(current["partial"])
        self.assertEqual(current["source"], "visible_minutes")
        progress = frame["day_progress"]
        self.assertEqual(progress["date"], "2025-09-01")
        self.assertEqual(progress["shown"], 3)
        self.assertEqual(progress["total"], 17)
        self.assertEqual(progress["first_time"], "2025-09-01 09:30:00")
        self.assertEqual(progress["last_time"], "2025-09-01 15:00:00")
        self.assertFalse(progress["completed"])
        for key in ("daily", "minute"):
            self.assertTrue(all(len(series) == len(frame[key]["rows"]) for series in frame[key]["indicators"].values()))
        self.assertNotIn("2025-09-03", json.dumps(frame))

    def test_buy_t_plus_one_next_day_sell_and_reopen(self):
        initial = self.create()
        buy = self.order(initial, "buy")
        self.assertEqual(buy.status_code, 200, buy.text)
        bought = buy.json()
        self.assertEqual(bought["cash"], 9000)
        self.assertEqual(bought["position"]["quantity"], 100)
        self.assertEqual(bought["position"]["available"], 0)
        rejected = self.order(bought, "sell", request_id="sell-same-day")
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertEqual(self.client.get("/api/paper/accounts/" + initial["id"]).json()["version"], bought["version"])
        advance = self.advance(bought)
        self.assertEqual(advance.status_code, 200, advance.text)
        next_day = advance.json()
        self.assertEqual(next_day["time"], "2025-09-02 09:30:00")
        self.assertEqual(next_day["position"]["available"], 100)
        self.assertEqual(next_day["position"]["unrealized_pnl"], 180)
        self.assertEqual(len(next_day["minute"]["rows"]), 1)
        self.assertEqual(next_day["daily"]["rows"][-2]["date"], "2025-09-01")
        self.assertEqual(next_day["daily"]["rows"][-2]["high"], 99)
        self.assertEqual(next_day["daily"]["rows"][-1]["date"], "2025-09-02")
        self.assertEqual(next_day["daily"]["rows"][-1]["high"], 11.8)
        self.assertEqual(next_day["daily"]["rows"][-1]["volume"], 100)
        sell = self.order(next_day, "sell", request_id="sell-next-day")
        self.assertEqual(sell.status_code, 200, sell.text)
        sold = sell.json()
        self.assertEqual(sold["cash"], 10180)
        self.assertEqual(sold["equity"], 10180)
        self.assertEqual(sold["realized_pnl"], 180)
        self.assertEqual(sold["total_pnl"], 180)
        self.assertEqual(sold["position"]["quantity"], 0)
        self.client.close()
        self.client = TestClient(create_app(self.settings))
        resumed = self.client.get("/api/paper/accounts/" + initial["id"]).json()
        for key in ("id", "time", "version", "cash", "equity", "trades", "position"):
            self.assertEqual(resumed[key], sold[key])

    def test_start_date_preserves_real_auction_stages_without_synthesizing(self):
        auction = {**self.bars[0], "time": "2025-09-01 09:25:00", "open": 9.7,
                   "high": 9.7, "low": 9.7, "close": 9.7, "amount": 97000}
        self.bars.append(auction)
        self.write_minutes()
        first = self.create(start_date="2025-09-01")
        self.assertEqual(first["time"], "2025-09-01 09:25:00")
        self.assertEqual([row["time"] for row in first["minute"]["rows"]], [first["time"]])
        self.assertEqual(first["day_progress"]["total"], 18)
        second = self.advance(first, "step").json()
        self.assertEqual(second["time"], "2025-09-01 09:30:00")
        third = self.advance(second, "step", request_id="advance-stage-three").json()
        self.assertEqual(third["time"], "2025-09-01 09:45:00")
        following = self.create(start_date="2025-09-02")
        self.assertEqual(following["time"], "2025-09-02 09:30:00")
        self.assertEqual(following["day_progress"]["total"], 17)
        self.assertNotIn("2025-09-02 09:25:00", json.dumps(following))
        explicit = self.create(start_time="2025-09-01 09:25:00")
        self.assertEqual(explicit["time"], first["time"])

    def test_start_date_validation_and_default_use_actual_first_stage(self):
        for payload in ({"start_date": "2025-02-30"}, {"start_date": "2025-9-1"},
                        {"start_date": "2025-09-01", "start_time": "2025-09-01 10:00:00"}):
            with self.subTest(payload=payload):
                response = self.client.post("/api/paper/accounts", json={"code": "002624", **payload})
                self.assertEqual(response.status_code, 400 if "start_time" in payload else 422, response.text)
        missing = self.client.post("/api/paper/accounts", json={"code": "002624", "start_date": "2025-09-04"})
        self.assertEqual(missing.status_code, 400, missing.text)
        default = self.client.post("/api/paper/accounts", json={"code": "002624"})
        self.assertEqual(default.status_code, 200, default.text)
        self.assertEqual(default.json()["time"], "2025-09-01 09:30:00")
        self.bars = [row for row in self.bars if row["time"] != "2025-09-03 09:30:00"]
        self.write_minutes()
        no_auction = self.create(start_date="2025-09-03")
        self.assertEqual(no_auction["time"], "2025-09-03 09:45:00")
        self.assertEqual(no_auction["day_progress"]["total"], 16)

    def test_last_stage_flips_date_and_starts_a_new_dynamic_daily_candle(self):
        before = self.create(start_time="2025-09-01 14:45:00")
        end = self.advance(before, "step").json()
        self.assertEqual(end["time"], "2025-09-01 15:00:00")
        self.assertTrue(end["day_progress"]["completed"])
        self.assertEqual(end["day_progress"]["shown"], 17)
        self.assertTrue(all(row["date"] < "2025-09-01" for row in end["daily"]["rows"][:-1]))
        self.assertEqual(end["daily"]["rows"][-1]["date"], "2025-09-01")
        self.assertFalse(end["daily"]["rows"][-1]["partial"])
        self.assertTrue(end["daily"]["rows"][-1]["complete"])
        self.assertEqual(end["daily"]["rows"][-1]["high"], 99)
        flipped = self.advance(end, "step", request_id="flip-date-0001").json()
        self.assertEqual(flipped["time"], "2025-09-02 09:30:00")
        self.assertEqual(len(flipped["minute"]["rows"]), 1)
        self.assertEqual(flipped["day_progress"]["shown"], 1)
        self.assertFalse(flipped["day_progress"]["completed"])
        self.assertEqual(flipped["daily"]["rows"][-2]["date"], "2025-09-01")
        self.assertEqual(flipped["daily"]["rows"][-2]["high"], 99)
        self.assertEqual(flipped["daily"]["rows"][-1]["date"], "2025-09-02")
        self.assertEqual(flipped["daily"]["rows"][-1]["close"], 11.8)
        self.assertEqual(flipped["daily"]["rows"][-1]["volume"], 100)
        self.assertTrue(flipped["daily"]["rows"][-1]["partial"])
        tail = self.create(start_time="2025-09-03 15:00:00")
        self.assertTrue(tail["available_end"])
        self.assertFalse(tail["can_advance"])
        self.assertFalse(tail["can_next_day"])
        response = self.advance(tail, "step")
        self.assertEqual(response.status_code, 400)
        preserved = self.client.get("/api/paper/accounts/" + tail["id"]).json()
        self.assertEqual(preserved["version"], tail["version"])

    def test_dynamic_daily_ohlcv_and_ma_recompute_at_each_stage(self):
        history_path = self.history / "002624_kline.json"
        document = json.loads(history_path.read_text(encoding="utf-8"))
        document["data"] = [{"day": day, "open": price, "high": price, "low": price,
                             "close": price, "volume": 100, "amount_wan": .1, "change": 0}
                            for day, price in ((20250826, 6), (20250827, 7), (20250828, 8))] + document["data"]
        for row in document["data"]:
            if row["day"] == 20250901:
                row.update(high=999, low=1, close=88, volume=100000)
        history_path.write_text(json.dumps(document), encoding="utf-8")
        for row in self.bars:
            if row["time"] == "2025-09-01 09:45:00":
                row.update(open=10, high=10.3, low=9.7, close=10.2, amount=204000)
            elif row["time"] == "2025-09-01 10:00:00":
                row.update(open=10.2, high=10.6, low=9.6, close=10.4, volume=30000, amount=312000)
        self.write_minutes()
        frame = self.create(start_date="2025-09-01")
        expectations = [
            ("09:30", (9.8, 9.8, 9.8, 9.8, 100, 98000), 7.96),
            ("09:45", (9.8, 10.3, 9.7, 10.2, 300, 302000), 8.04),
            ("10:00", (9.8, 10.6, 9.6, 10.4, 600, 614000), 8.08),
        ]
        for index, (slot, expected, ma5) in enumerate(expectations):
            if index:
                response = self.advance(frame, "step", request_id="dynamic-stage-" + str(index))
                self.assertEqual(response.status_code, 200, response.text)
                frame = response.json()
            current = frame["daily"]["rows"][-1]
            self.assertEqual(frame["time"], "2025-09-01 " + slot + ":00")
            self.assertEqual(tuple(current[field] for field in ("open", "high", "low", "close", "volume", "amount")), expected)
            self.assertEqual(len(frame["daily"]["rows"]), 5)
            self.assertTrue(all(row["date"] < "2025-09-01" for row in frame["daily"]["rows"][:-1]))
            self.assertAlmostEqual(frame["daily"]["indicators"]["ma5"][-1], ma5)
            self.assertTrue(current["partial"])
            self.assertEqual(current["as_of"], frame["time"])

    def test_missing_amount_and_missing_slot_are_not_filled_in_dynamic_daily(self):
        for row in self.bars:
            if row["time"] == "2025-09-01 09:45:00":
                row["amount"] = None
        self.bars = [row for row in self.bars if row["time"] != "2025-09-01 10:00:00"]
        self.write_minutes()
        first = self.create(start_date="2025-09-01")
        self.assertEqual(first["daily"]["rows"][-1]["amount"], 98000)
        second = self.advance(first, "step").json()
        self.assertIsNone(second["daily"]["rows"][-1]["amount"])
        self.assertEqual(second["daily"]["rows"][-1]["volume"], 300)
        skipped = self.advance(second, "step", request_id="missing-stage-step").json()
        self.assertEqual(skipped["time"], "2025-09-01 10:15:00")
        self.assertEqual([row["time"][11:16] for row in skipped["minute"]["rows"]], ["09:30", "09:45", "10:15"])
        self.assertEqual(skipped["daily"]["rows"][-1]["volume"], 500)
        self.assertTrue(skipped["daily"]["rows"][-1]["partial"])
        last = self.create(start_time="2025-09-01 15:00:00")
        self.assertTrue(last["day_progress"]["completed"])
        self.assertTrue(last["daily"]["rows"][-1]["partial"])
        self.assertFalse(last["daily"]["rows"][-1]["complete"])
        self.assertIsNone(last["daily"]["rows"][-1]["amount"])

    def test_legacy_split_auction_snapshot_preserves_account_cursor_and_trades(self):
        initial = self.create()
        bought = self.order(initial, "buy").json()
        repository = self.app.state.repository
        minute = repository.intraday("002624")
        regular = [row for row in minute["rows"] if row["time"][11:16] in SLOTS]
        auctions = [row for row in minute["rows"] if row["time"][11:16] == "09:30"]
        legacy = {"code": "002624", "name": minute["name"], "minute": regular,
                  "auctions": auctions, "daily": repository.daily("002624")["rows"],
                  "price_basis": minute["price_basis"]}
        with sqlite3.connect(self.settings.paper_db) as connection:
            snapshot_id, encoded = connection.execute("SELECT snapshot_id,state FROM paper_accounts WHERE id=?", (initial["id"],)).fetchone()
            current = json.loads(encoded)
            state = {key: current[key] for key in ("id", "code", "name", "start_time", "version", "initial_cash",
                "cash", "realized_pnl", "t_plus_one", "lots", "trades", "navigation_warning")}
            state["cursor"] = next(i for i, row in enumerate(regular) if row["time"] == bought["time"])
            state["time"] = bought["time"]
            connection.execute("UPDATE paper_snapshots SET data=? WHERE id=?", (json.dumps(legacy), snapshot_id))
            connection.execute("UPDATE paper_accounts SET state=? WHERE id=?", (json.dumps(state), initial["id"]))
        self.client.close()
        self.client = TestClient(create_app(self.settings))
        restored = self.client.get("/api/paper/accounts/" + initial["id"]).json()
        for key in ("id", "time", "version", "cash", "equity", "trades", "position"):
            self.assertEqual(restored[key], bought[key])
        self.assertEqual([row["time"][11:16] for row in restored["minute"]["rows"]], ["09:30", "09:45", "10:00"])
        moved = self.advance(restored, "step", request_id="legacy-step-0001").json()
        self.assertEqual(moved["time"], "2025-09-01 10:15:00")
        self.client.close()
        self.client = TestClient(create_app(self.settings))
        reopened = self.client.get("/api/paper/accounts/" + initial["id"]).json()
        self.assertEqual(reopened["time"], moved["time"])
        tomorrow = self.advance(reopened, request_id="legacy-next-day").json()
        self.assertEqual(tomorrow["time"], "2025-09-02 09:30:00")
        self.assertEqual(tomorrow["position"]["available"], 100)

    def test_retry_is_idempotent_stale_version_is_conflict_accounts_are_isolated(self):
        initial, other = self.create(), self.create()
        first = self.order(initial, "buy")
        duplicate = self.order(initial, "buy")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        self.assertEqual(first.json()["version"], duplicate.json()["version"])
        self.assertEqual(duplicate.json()["position"]["quantity"], 100)
        self.assertEqual(len(duplicate.json()["trades"]), 1)
        stale = self.order(initial, "buy", request_id="stale-order")
        self.assertEqual(stale.status_code, 409, stale.text)
        reuse = self.order(initial, "buy", quantity=200)
        self.assertEqual(reuse.status_code, 409, reuse.text)
        other_now = self.client.get("/api/paper/accounts/" + other["id"]).json()
        self.assertEqual(other_now["cash"], 10000)
        self.assertEqual(other_now["position"]["quantity"], 0)

    def test_invalid_orders_and_cross_origin_requests_cannot_change_account(self):
        initial = self.create()
        for quantity in (True, 0, -100, 1, 150, 100.5, "100", None):
            with self.subTest(quantity=quantity):
                response = self.order(initial, "buy", quantity=quantity)
                self.assertEqual(response.status_code, 422, response.text)
        for side in ("buy", "sell"):
            rejected = self.order(initial, side, quantity=1000000)
            self.assertEqual(rejected.status_code, 400, rejected.text)
        payload = {"side": "buy", "quantity": 100, "expected_version": initial["version"], "request_id": "forbidden-origin"}
        forbidden = self.client.post("/api/paper/accounts/{}/orders".format(initial["id"]), json=payload,
                                     headers={"Origin": "https://unrelated.example"})
        self.assertEqual(forbidden.status_code, 403)
        now = self.client.get("/api/paper/accounts/" + initial["id"])
        self.assertEqual(now.headers["cache-control"], "no-store")
        self.assertEqual(now.json()["cash"], initial["cash"])
        self.assertEqual(now.json()["version"], initial["version"])
        self.assertEqual(now.json()["trades"], [])

    def test_concurrent_retry_and_optimistic_version_have_one_fill(self):
        initial = self.create()
        path = "/api/paper/accounts/{}/orders".format(initial["id"])
        payload = {"side": "buy", "quantity": 100, "expected_version": initial["version"],
                   "request_id": "concurrent-identical"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.client.post(path, json=payload), range(2)))
        self.assertEqual([response.status_code for response in responses], [200, 200])
        latest = self.client.get("/api/paper/accounts/" + initial["id"]).json()
        self.assertEqual(latest["position"]["quantity"], 100)
        self.assertEqual(len(latest["trades"]), 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda i: self.client.post(path, json={
                **payload, "expected_version": latest["version"], "request_id": "different-request-" + str(i)}), range(2)))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
        final = self.client.get("/api/paper/accounts/" + initial["id"]).json()
        self.assertEqual(final["position"]["quantity"], 200)
        self.assertEqual(len(final["trades"]), 2)
        self.assertEqual(final["cash"], 8000)

    def test_creation_retry_and_advanced_order_retry_do_not_duplicate(self):
        initial = self.create(request_id="creation-retry-0001")
        duplicate = self.create(request_id="creation-retry-0001")
        self.assertEqual(initial["id"], duplicate["id"])
        invalid_reuse = self.client.post("/api/paper/accounts", json={"code": "002624",
            "start_time": "2025-09-01 10:00:00", "initial_cash": 20000, "t_plus_one": True,
            "request_id": "creation-retry-0001"})
        self.assertEqual(invalid_reuse.status_code, 409, invalid_reuse.text)
        bought = self.order(initial, "buy").json()
        advanced = self.advance(bought).json()
        late_retry = self.order(initial, "buy")
        self.assertEqual(late_retry.status_code, 200, late_retry.text)
        self.assertEqual(late_retry.json()["time"], advanced["time"])
        self.assertEqual(late_retry.json()["version"], advanced["version"])
        self.assertEqual(late_retry.json()["position"]["quantity"], 100)
        self.assertEqual(len(late_retry.json()["trades"]), 1)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 1)

    def test_source_change_preserves_ledger_and_blocks_new_trades(self):
        initial = self.create()
        bought = self.order(initial, "buy").json()
        old = self.minute_path.stat().st_mtime_ns
        self.bars[1]["close"] = 9.95
        self.write_minutes()
        os.utime(self.minute_path, ns=(old + 1000000, old + 1000000))
        frame = self.client.get("/api/paper/accounts/" + initial["id"])
        self.assertEqual(frame.status_code, 200, frame.text)
        self.assertTrue(frame.json()["source_changed"])
        self.assertEqual(frame.json()["cash"], bought["cash"])
        self.assertEqual(frame.json()["trades"], bought["trades"])
        rejected = self.order(bought, "buy", request_id="after-source-change")
        self.assertEqual(rejected.status_code, 409, rejected.text)

    def test_switch_skips_missing_time_and_preserves_old_position(self):
        self.add_stock("002623")
        self.add_stock("002625", missing_times=("2025-09-01 10:00:00",))
        self.add_stock("002626")
        initial = self.create(initial_cash=12000, t_plus_one=False)
        bought = self.order(initial, "buy").json()
        response = self.switch(bought, direction="next")
        self.assertEqual(response.status_code, 200, response.text)
        switched = response.json()
        self.assertEqual(switched["code"], "002626")
        self.assertEqual(switched["time"], bought["time"])
        self.assertEqual(switched["cash"], 12000)
        self.assertEqual(switched["initial_cash"], 12000)
        self.assertFalse(switched["rules"]["t_plus_one"])
        self.assertEqual(switched["position"]["quantity"], 0)
        self.assertEqual(switched["trades"], [])
        self.assertNotEqual(switched["id"], bought["id"])
        self.assertEqual(switched["navigation"]["skipped"], 1)
        retained = self.client.get("/api/paper/accounts/" + bought["id"]).json()
        self.assertEqual(retained, bought)
        previous = self.switch(bought, direction="previous", request_id="switch-previous-0001")
        self.assertEqual(previous.status_code, 200, previous.text)
        self.assertEqual(previous.json()["code"], "002623")
        selected = self.switch(bought, code="002626", request_id="switch-selected-0001")
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()["time"], bought["time"])

    def test_switch_retry_survives_concurrency_original_advance_and_reopen(self):
        self.add_stock("002626")
        initial = self.create()
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.switch(initial, direction="next"), range(2)))
        self.assertEqual([response.status_code for response in responses], [200, 200])
        target = responses[0].json()
        self.assertEqual(target["id"], responses[1].json()["id"])
        advanced = self.advance(initial).json()
        self.assertNotEqual(advanced["time"], initial["time"])
        late = self.switch(initial, direction="next")
        self.assertEqual(late.status_code, 200, late.text)
        self.assertEqual(late.json()["id"], target["id"])
        self.assertEqual(late.json()["time"], initial["time"])
        self.client.close()
        self.client = TestClient(create_app(self.settings))
        resumed = self.switch(initial, direction="next")
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["id"], target["id"])
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 2)
        changed = self.switch(initial, code="002626")
        self.assertEqual(changed.status_code, 409, changed.text)

    def test_switch_failures_do_not_create_accounts_or_mutate_positions(self):
        self.add_stock("002625", missing_times=("2025-09-01 10:00:00",))
        initial = self.create()
        bought = self.order(initial, "buy").json()
        cases = [({"direction": "previous"}, 400), ({"direction": "next"}, 400),
                 ({"code": "002625"}, 400), ({"code": "002624"}, 400), ({"code": "999999"}, 400),
                 ({"code": "002625", "direction": "next"}, 422), ({}, 422),
                 ({"direction": "next", "expected_version": initial["version"]}, 409)]
        for parameters, expected in cases:
            with self.subTest(parameters=parameters):
                response = self.switch(bought, **parameters)
                self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 1)
        self.assertEqual(self.client.get("/api/paper/accounts/" + bought["id"]).json(), bought)

    def test_switch_conflicts_if_original_advances_during_candidate_read(self):
        self.add_stock("002626")
        frame = self.create()
        entered, release = threading.Event(), threading.Event()
        repository = self.app.state.repository
        read = repository.intraday

        def delayed(code):
            if code == "002626":
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("Candidate reader was not released")
            return read(code)

        with patch.object(repository, "intraday", delayed), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.switch, frame, direction="next")
            try:
                self.assertTrue(entered.wait(5))
                advanced = self.advance(frame)
                self.assertEqual(advanced.status_code, 200, advanced.text)
            finally:
                release.set()
            response = pending.result(timeout=10)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 1)
        self.assertEqual(self.client.get("/api/paper/accounts/" + frame["id"]).json(), advanced.json())

    def test_filtered_switch_skips_unavailable_hit_and_respects_pool_boundaries(self):
        self.add_stock("002625", missing_times=("2025-09-01 10:00:00",))
        self.add_stock("002626")
        self.add_stock("002627")  # Outside the result pool and must never be selected.
        frame = self.create()
        pool = ["002624", "002625", "002626"]
        response = self.switch(frame, direction="next", codes=pool)
        self.assertEqual(response.status_code, 200, response.text)
        switched = response.json()
        self.assertEqual(switched["code"], "002626")
        self.assertEqual(switched["time"], frame["time"])
        self.assertEqual(switched["navigation"]["skipped"], 1)
        duplicate = self.switch(frame, direction="next", codes=pool)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        self.assertEqual(duplicate.json()["id"], switched["id"])
        different_pool = self.switch(frame, direction="next", codes=["002624", "002626"])
        self.assertEqual(different_pool.status_code, 409, different_pool.text)
        count_before = len(self.client.get("/api/paper/accounts").json()["accounts"])
        end = self.switch(switched, direction="next", codes=pool, request_id="filtered-end-0001")
        self.assertEqual(end.status_code, 400, end.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), count_before)
        previous = self.switch(switched, direction="previous", codes=pool, request_id="filtered-prev-0001")
        self.assertEqual(previous.status_code, 200, previous.text)
        self.assertEqual(previous.json()["code"], "002624")
        self.assertEqual(previous.json()["navigation"]["skipped"], 1)
        self.assertEqual(self.client.get("/api/paper/accounts/" + frame["id"]).json(), frame)

    def test_filtered_switch_enters_first_or_last_hit_when_current_is_outside_pool(self):
        for code in ("002621", "002622", "002626"):
            self.add_stock(code)
        frame = self.create()
        # Both hits lie below the current code: entry follows pool order, not
        # ordinary catalogue neighbors relative to the current code.
        pool = ["002621", "002622"]
        first = self.switch(frame, direction="next", codes=pool, request_id="pool-first-0001")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["code"], "002621")
        last = self.switch(frame, direction="previous", codes=pool, request_id="pool-last-0001")
        self.assertEqual(last.status_code, 200, last.text)
        self.assertEqual(last.json()["code"], "002622")

    def test_filtered_switch_rejects_invalid_pools_without_creating_accounts(self):
        self.add_stock("002626")
        frame = self.create()
        invalid = [
            {"direction": "next", "codes": []},
            {"codes": ["002626"]},
            {"code": "002626", "codes": ["002626"]},
            {"direction": "next", "code": "002626", "codes": ["002626"]},
            {"direction": "next", "codes": ["002626", "002626"]},
            {"direction": "next", "codes": ["2626"]},
            {"direction": "next", "codes": [2626]},
            {"direction": "next", "codes": ["ABCDEF"]},
            {"direction": "next", "codes": [None]},
            {"direction": "next", "codes": [str(index).zfill(6) for index in range(10001)]},
        ]
        for parameters in invalid:
            with self.subTest(pool_size=len(parameters["codes"]), parameters={key: value for key, value in parameters.items() if key != "codes"}):
                response = self.switch(frame, **parameters)
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 1)
        self.assertEqual(self.client.get("/api/paper/accounts/" + frame["id"]).json(), frame)

    def test_screen_api_uses_daily_signal_candle_and_excludes_current_and_future_days(self):
        self.seed_screen_samples()
        frame = self.create()
        job = self.screen(frame, lookback=1)
        self.assertEqual(job["account_id"], frame["id"])
        self.assertEqual(job["as_of"], frame["time"])
        self.assertEqual(job["daily_as_of"], "2025-08-29")
        self.assertEqual(job["window_start"], "2025-08-29")
        self.assertEqual(job["total"], 2)
        self.assertEqual(job["scanned"], 2)
        self.assertEqual(job["matched"], 1)
        self.assertEqual(job["matched_stocks"], 1)
        self.assertEqual([row["code"] for row in job["results"]], ["002624"])
        hit = job["results"][0]
        self.assertEqual(hit["signal_id"], "002624_d_20250829")
        self.assertEqual(hit["signal_time"], "2025-08-29 15:00:00")
        self.assertEqual(hit["date"], "2025-08-29")
        self.assertEqual(hit["period"], "d")
        self.assertEqual(hit["close"], 20)
        self.assertNotIn("latest_time", hit)
        self.assertNotIn("bars_ago", hit)
        self.assertGreater(hit["dif"], hit["dea"])
        self.assertAlmostEqual(hit["hist"], 2 * (hit["dif"] - hit["dea"]))
        self.assertNotIn("2025-09-02", json.dumps(job))
        self.assertEqual(self.client.get("/api/paper/accounts/" + frame["id"]).json(), frame)

    def test_daily_screen_keeps_both_historical_events_after_death_cross_and_missing_latest_day(self):
        self.seed_signal_samples()
        frame = self.create()
        job = self.screen(frame)
        self.assertEqual(job["window_start"], self.signal_days[-20].isoformat())
        self.assertEqual(job["matched"], 4)
        self.assertEqual(job["matched_stocks"], 2)
        self.assertEqual([(hit["date"], hit["code"]) for hit in job["results"]],
            [(day, code) for day in self.signal_dates for code in ("002624", "002625")])
        for hit in job["results"]:
            self.assertEqual(hit["close"], 40 if hit["date"] == self.signal_dates[0] else 100)
            self.assertEqual(hit["signal_time"], hit["date"] + " 15:00:00")
            self.assertGreater(hit["hist"], 0)
        # Changing bars after both signals cannot replace their recorded prices
        # or indicator values. The reference account's own files stay intact.
        path = self.history / "002625_kline.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        for row in document["data"]:
            if row["day"] > int(self.signal_dates[-1].replace("-", "")):
                row.update(open=999, high=999, low=999, close=999, volume=0)
        path.write_text(json.dumps(document), encoding="utf-8")
        updated = self.screen(frame)
        original = {hit["signal_id"]: hit for hit in job["results"]}
        current = {hit["signal_id"]: hit for hit in updated["results"]}
        for signal_id, event in original.items():
            self.assertEqual(current[signal_id], event)
        self.assertEqual(self.client.get("/api/paper/accounts/" + frame["id"]).json(), frame)

    def test_signal_open_uses_signal_close_daily_source_and_keeps_prior_account(self):
        self.seed_signal_samples()
        frame = self.create(initial_cash=12000, t_plus_one=False)
        bought = self.order(frame, "buy").json()
        job = self.screen(bought)
        event = job["results"][0]
        response = self.signal(bought, job, signal_id=event["signal_id"])
        self.assertEqual(response.status_code, 200, response.text)
        opened = response.json()
        self.assertNotEqual(opened["id"], bought["id"])
        self.assertEqual(opened["time"], event["signal_time"])
        self.assertEqual(opened["start_time"], event["signal_time"])
        self.assertEqual(opened["code"], event["code"])
        self.assertEqual(opened["signal"], {**event, "job_id": job["id"]})
        self.assertEqual(opened["initial_cash"], 12000)
        self.assertEqual(opened["cash"], 12000)
        self.assertFalse(opened["rules"]["t_plus_one"])
        self.assertEqual(opened["position"]["quantity"], 0)
        self.assertEqual(opened["trades"], [])
        self.assertEqual(opened["current_price"], 10)
        latest = opened["daily"]["rows"][-1]
        self.assertEqual(latest["date"], event["date"])
        self.assertEqual(latest["close"], event["close"])
        self.assertEqual(latest["source"], "daily_signal_close")
        self.assertTrue(latest["complete"])
        self.assertFalse(latest["partial"])
        self.assertTrue(opened["warnings"])
        self.assertTrue(all(row["date"] <= event["date"] for row in opened["daily"]["rows"]))
        self.assertTrue(all(row["date"] == event["date"] and row["time"] <= event["signal_time"]
                            for row in opened["minute"]["rows"]))
        self.assertEqual(self.client.get("/api/paper/accounts/" + bought["id"]).json(), bought)
        traded = self.order(opened, "buy", request_id="signal-open-buy-0001")
        self.assertEqual(traded.status_code, 200, traded.text)
        self.assertEqual(traded.json()["cash"], 11000)
        self.assertEqual(traded.json()["signal"], opened["signal"])
        self.assertEqual(traded.json()["daily"]["rows"][-1]["close"], 40)
        self.client.close()
        self.client = TestClient(create_app(self.settings))
        restored = self.client.get("/api/paper/accounts/" + opened["id"])
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json(), traded.json())

    def test_signal_navigation_keeps_same_stock_events_distinct_and_skips_missing_close(self):
        self.seed_signal_samples()
        frame = self.create()
        job = self.screen(frame)
        first = self.signal(frame, job, direction="next")
        self.assertEqual(first.status_code, 200, first.text)
        opened = first.json()
        self.assertEqual(opened["signal"]["signal_id"], job["results"][0]["signal_id"])
        advanced = self.advance(opened, request_id="signal-advance-0001")
        self.assertEqual(advanced.status_code, 200, advanced.text)
        self.assertNotEqual(advanced.json()["date"], opened["date"])
        following = self.signal(advanced.json(), job, direction="next",
            current_signal_id=opened["signal"]["signal_id"], request_id="signal-next-0001")
        self.assertEqual(following.status_code, 200, following.text)
        second = following.json()
        self.assertEqual(second["code"], opened["code"])
        self.assertNotEqual(second["signal"]["signal_id"], opened["signal"]["signal_id"])
        self.assertEqual(second["date"], self.signal_dates[1])
        self.assertEqual(second["navigation"]["skipped"], 1)
        previous = self.signal(second, job, direction="previous",
            current_signal_id=second["signal"]["signal_id"], request_id="signal-prev-0001")
        self.assertEqual(previous.status_code, 200, previous.text)
        self.assertEqual(previous.json()["time"], opened["time"])
        self.assertEqual(previous.json()["navigation"]["skipped"], 1)
        last = self.signal(frame, job, direction="previous", request_id="signal-last-0001")
        self.assertEqual(last.status_code, 200, last.text)
        self.assertEqual(last.json()["signal"]["signal_id"], job["results"][-1]["signal_id"])
        count = len(self.client.get("/api/paper/accounts").json()["accounts"])
        boundary = self.signal(last.json(), job, direction="next",
            current_signal_id=job["results"][-1]["signal_id"], request_id="signal-end-0001")
        self.assertEqual(boundary.status_code, 400, boundary.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), count)

    def test_signal_retry_is_durable_and_invalid_targets_do_not_create_accounts(self):
        self.seed_signal_samples()
        frame = self.create()
        job = self.screen(frame)
        signal_id = job["results"][0]["signal_id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.signal(frame, job, signal_id=signal_id), range(2)))
        self.assertEqual([response.status_code for response in responses], [200, 200])
        opened = responses[0].json()
        self.assertEqual(opened["id"], responses[1].json()["id"])
        advanced = self.advance(frame).json()
        retried = self.signal(frame, job, signal_id=signal_id)
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["id"], opened["id"])
        conflict = self.signal(frame, job, signal_id=job["results"][2]["signal_id"])
        self.assertEqual(conflict.status_code, 409, conflict.text)
        cases = [({"signal_id": job["results"][1]["signal_id"]}, 400),
                 ({"signal_id": "002624_d_20250901"}, 400),
                 ({"direction": "next", "current_signal_id": "002624_d_20250901"}, 400),
                 ({"signal_id": signal_id, "direction": "next"}, 422), ({}, 422),
                 ({"signal_id": signal_id, "expected_version": frame["version"]}, 409)]
        for index, (parameters, status) in enumerate(cases):
            with self.subTest(parameters=parameters):
                response = self.signal(advanced, job, request_id="invalid-signal-" + str(index), **parameters)
                self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 2)
        self.client.close()
        self.client = TestClient(create_app(self.settings))
        resumed = self.signal(frame, job, signal_id=signal_id)
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["id"], opened["id"])
        self.assertEqual(resumed.json()["signal"], opened["signal"])
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 2)

    def test_signal_source_recheck_ignores_later_prices_but_rejects_changed_signal_candle(self):
        self.seed_signal_samples()
        frame = self.create()
        job = self.screen(frame)
        event = job["results"][-1]
        path = self.history / "002625_kline.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        for row in document["data"]:
            if row["day"] > int(event["date"].replace("-", "")):
                row.update(open=777, high=777, low=777, close=777, volume=0)
        path.write_text(json.dumps(document), encoding="utf-8")
        allowed = self.signal(frame, job, signal_id=event["signal_id"], request_id="later-data-changes")
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["signal"], {**event, "job_id": job["id"]})
        self.assertEqual(allowed.json()["daily"]["rows"][-1]["close"], event["close"])
        for row in document["data"]:
            if row["day"] == int(event["date"].replace("-", "")):
                row.update(open=90, high=90, low=90, close=90)
        path.write_text(json.dumps(document), encoding="utf-8")
        denied = self.signal(frame, job, signal_id=event["signal_id"], request_id="past-data-changes")
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 2)

    def test_signal_navigation_rejects_running_screen_and_unknown_job(self):
        self.seed_signal_samples()
        frame = self.create()
        unknown = self.signal(frame, {"id": "unknown-screen-job"}, direction="next")
        self.assertEqual(unknown.status_code, 404, unknown.text)
        service = self.app.state.screen_service
        entered, release = threading.Event(), threading.Event()
        read = service.repo.daily

        def delayed(code):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Test screen reader was not released")
            return read(code)

        with patch.object(service.repo, "daily", delayed):
            response = self.client.post("/api/paper/screens", json={"account_id": frame["id"], "lookback": 20})
            self.assertEqual(response.status_code, 200, response.text)
            try:
                self.assertTrue(entered.wait(5))
                rejected = self.signal(frame, response.json(), direction="next")
                self.assertEqual(rejected.status_code, 400, rejected.text)
                self.assertEqual(len(self.client.get("/api/paper/accounts").json()["accounts"]), 1)
            finally:
                release.set()
            self.wait_screen(response.json()["id"])

    def test_running_screen_keeps_original_account_cutoff_while_replay_advances(self):
        self.seed_screen_samples()
        frame = self.create()
        service = self.app.state.screen_service
        entered, release = threading.Event(), threading.Event()
        read = service.repo.daily

        def delayed(code):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Test reader was not released")
            return read(code)

        with patch.object(service.repo, "daily", delayed):
            response = self.client.post("/api/paper/screens", json={"account_id": frame["id"], "period": "d"})
            self.assertEqual(response.status_code, 200, response.text)
            try:
                self.assertTrue(entered.wait(5))
                pending = self.client.get("/api/paper/screens/" + response.json()["id"]).json()
                self.assertEqual(pending["status"], "running")
                self.assertEqual(pending["scanned"], 0)
                moved = self.advance(frame)
                self.assertEqual(moved.status_code, 200, moved.text)
                self.assertEqual(moved.json()["date"], "2025-09-02")
            finally:
                release.set()
            finished = self.wait_screen(response.json()["id"])
        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual(finished["as_of"], "2025-09-01 10:00:00")
        self.assertEqual(finished["daily_as_of"], "2025-08-29")
        self.assertEqual(finished["results"][0]["signal_time"], "2025-08-29 15:00:00")

    def test_screen_list_restores_completed_jobs_for_the_selected_account(self):
        self.seed_screen_samples()
        selected, other = self.create(), self.create()
        self.assertEqual(self.client.get("/api/paper/screens").json(), {"jobs": []})
        jobs = []
        for frame, lookback in ((selected, 1), (other, 1), (selected, 20)):
            response = self.client.post("/api/paper/screens", json={"account_id": frame["id"], "period": "d", "lookback": lookback})
            self.assertEqual(response.status_code, 200, response.text)
            jobs.append(self.wait_screen(response.json()["id"]))
        # A new HTTP client represents a reloaded browser; server jobs survive.
        with TestClient(self.app) as refreshed:
            listed = refreshed.get("/api/paper/screens", params={"account_id": selected["id"]})
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(listed.headers["cache-control"], "no-store")
            self.assertEqual(listed.json()["jobs"], [jobs[2], jobs[0]])
            other_jobs = refreshed.get("/api/paper/screens", params={"account_id": other["id"]})
            self.assertEqual(other_jobs.json()["jobs"], [jobs[1]])
            self.assertEqual(refreshed.get("/api/paper/screens").json()["jobs"], list(reversed(jobs)))
            absent = refreshed.get("/api/paper/screens", params={"account_id": "unknown-account"})
            self.assertEqual(absent.status_code, 200, absent.text)
            self.assertEqual(absent.json(), {"jobs": []})
            malformed = refreshed.get("/api/paper/screens", params={"account_id": "bad"})
            self.assertEqual(malformed.status_code, 422, malformed.text)

    def test_screen_list_restores_running_task_before_completion(self):
        self.seed_screen_samples()
        frame = self.create()
        service = self.app.state.screen_service
        entered, release = threading.Event(), threading.Event()
        read = service.repo.daily

        def delayed(code):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Test screen reader was not released")
            return read(code)

        with patch.object(service.repo, "daily", delayed):
            response = self.client.post("/api/paper/screens", json={"account_id": frame["id"]})
            self.assertEqual(response.status_code, 200, response.text)
            try:
                self.assertTrue(entered.wait(5))
                listed = self.client.get("/api/paper/screens", params={"account_id": frame["id"]})
                self.assertEqual(listed.status_code, 200, listed.text)
                self.assertEqual(len(listed.json()["jobs"]), 1)
                running = listed.json()["jobs"][0]
                self.assertEqual(running["id"], response.json()["id"])
                self.assertEqual(running["status"], "running")
                self.assertEqual(running["as_of"], frame["time"])
            finally:
                release.set()
            finished = self.wait_screen(response.json()["id"])
        self.assertEqual(finished["status"], "completed", finished)
        self.assertEqual(self.client.get("/api/paper/screens", params={"account_id": frame["id"]}).json()["jobs"], [finished])

    def test_screen_http_validation_and_cancel_do_not_change_account(self):
        self.seed_screen_samples()
        frame = self.create()
        for extra in ({"as_of": "2026-12-01 15:00:00"}, {"daily_as_of": "2026-11-30"},
                      {"window_start": "2025-08-01"}, {"period": "15m"}, {"period": "5m"},
                      {"lookback": 0}, {"lookback": 21}, {"lookback": True}):
            with self.subTest(extra=extra):
                response = self.client.post("/api/paper/screens", json={"account_id": frame["id"], **extra})
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.client.get("/api/paper/screens/no-such-job").status_code, 404)
        self.assertEqual(self.client.post("/api/paper/screens/no-such-job/cancel").status_code, 404)
        service = self.app.state.screen_service
        entered, release = threading.Event(), threading.Event()
        read = service.repo.daily

        def delayed(code):
            entered.set()
            release.wait(10)
            return read(code)

        with patch.object(service.repo, "daily", delayed):
            response = self.client.post("/api/paper/screens", json={"account_id": frame["id"]})
            self.assertEqual(response.status_code, 200, response.text)
            try:
                self.assertTrue(entered.wait(5))
                cancelled = self.client.post("/api/paper/screens/" + response.json()["id"] + "/cancel")
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                self.assertEqual(cancelled.json()["status"], "cancelled")
                self.assertEqual(cancelled.json()["results"], [])
            finally:
                release.set()
            # Join only this test worker so temporary source cleanup cannot race it.
            service._executor.shutdown(wait=True)
        self.assertEqual(self.client.get("/api/paper/accounts/" + frame["id"]).json(), frame)

    def test_screen_requires_prior_daily_rejects_15m_and_guards_changed_source(self):
        self.seed_screen_samples()
        history_path = self.history / "002624_kline.json"
        document = json.loads(history_path.read_text(encoding="utf-8"))
        document["data"] = [row for row in document["data"] if row["day"] >= 20250901]
        history_path.write_text(json.dumps(document), encoding="utf-8")
        frame = self.create()
        daily = self.client.post("/api/paper/screens", json={"account_id": frame["id"], "period": "d"})
        self.assertEqual(daily.status_code, 400, daily.text)
        minute = self.client.post("/api/paper/screens", json={"account_id": frame["id"], "period": "15m"})
        self.assertEqual(minute.status_code, 422, minute.text)
        old = self.minute_path.stat().st_mtime_ns
        os.utime(self.minute_path, ns=(old + 1000000, old + 1000000))
        for path, payload in (("/api/paper/screens", {"account_id": frame["id"]}),
                              ("/api/paper/accounts/" + frame["id"] + "/switch",
                               {"expected_version": frame["version"], "request_id": "source-change-switch", "direction": "next"})):
            rejected = self.client.post(path, json=payload)
            self.assertEqual(rejected.status_code, 409, rejected.text)

    def test_storage_configuration_stays_outside_sources_and_resolves_relative_paths(self):
        for directory in (self.history, self.minutes, self.ticks):
            with self.subTest(directory=directory), self.assertRaisesRegex(ValueError, "paper_db"):
                Settings(history_dirs=[self.history], history_15m_dirs=[self.minutes], tick_root=self.ticks,
                         cache_dir=self.root / "cache", paper_db=directory / "ledger.sqlite3",
                         kline_update_dir=self.root / "updates")
        config = self.root / "config.json"
        config.write_text(json.dumps({"history_dirs": ["history"], "history_15m_dirs": ["minutes"],
            "tick_root": "ticks", "cache_dir": "cache", "paper_db": "practice/accounts.sqlite3",
            "kline_update_dir": "updates"}), encoding="utf-8")
        loaded = load_settings(config)
        self.assertEqual(loaded.paper_db, self.root / "practice" / "accounts.sqlite3")
        self.assertFalse(loaded.paper_db.exists())


if __name__ == "__main__":
    unittest.main()
