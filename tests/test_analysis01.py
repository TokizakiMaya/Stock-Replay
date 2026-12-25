"""Independent fixtures for volume timing, leakage and missing-day rules."""

import json
import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from app.analysis01.engine import OUTPUT_FIELDS, SLOTS, analyze_stock


class Analysis01Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.history = self.root / "daily"
        self.minutes = self.root / "minutes"
        self.history.mkdir()
        self.minutes.mkdir()
        self.calendar = []
        day = date(2024, 1, 1)
        while len(self.calendar) < 70:
            if day.weekday() < 5:
                self.calendar.append(day.isoformat())
            day += timedelta(days=1)
        self.bars = {}
        for di, day in enumerate(self.calendar):
            price = round(100 + di * .1, 2)
            self.bars[day] = [{"time": day + " " + slot + ":00", "day": day.replace("-", ""),
                               "open": price, "high": price + 1, "low": price - 1,
                               "close": price, "volume": 1000, "source": "tick"} for slot in SLOTS]
        self.omit_days = set()
        self.omit_slots = set()
        self.daily_overrides = {}
        self.extra_bars = []
        self.adjust = "none"

    def tearDown(self):
        self.temp.cleanup()

    def bar(self, di, slot=0):
        return self.bars[self.calendar[di]][slot]

    def spike(self, di, slots, multiplier=2.5):
        for slot in slots:
            self.bar(di, slot)["volume"] *= multiplier

    def write(self):
        daily, minutes = [], []
        previous = None
        for di, day in enumerate(self.calendar):
            bars = self.bars[day]
            close = bars[-1]["close"]
            record = {"day": int(day.replace("-", "")), "open": bars[0]["open"],
                      "high": max(row["high"] for row in bars), "low": min(row["low"] for row in bars),
                      "close": close, "change": round(close - previous, 8) if previous is not None else 0}
            record.update(self.daily_overrides.get(di, {}))
            daily.append(record)
            previous = close
            if di not in self.omit_days:
                minutes.extend(row for slot, row in enumerate(bars) if (di, slot) not in self.omit_slots)
        minutes.extend(self.extra_bars)
        (self.history / "002624_kline.json").write_text(json.dumps({"code": "002624", "name": "测试", "data": daily}), encoding="utf-8")
        (self.minutes / "002624_kline.json").write_text(json.dumps({"code": "002624", "name": "测试", "data": minutes,
                "period": "15m", "adjust": self.adjust, "source": "tick", "volume_unit": "share"}), encoding="utf-8")

    def run_analysis(self, **kwargs):
        self.write()
        return analyze_stock("002624", [self.history], [self.minutes], self.calendar, **kwargs)

    def row(self, result, di, threshold=2.0):
        return next(row for row in result["rows"] if row["date"] == self.calendar[di] and row["threshold"] == threshold)

    def test_same_slot_median_excludes_current_and_future(self):
        for di in range(5, 25):
            self.bar(di)["volume"] = 1000 + (di - 5) * 100
        self.bar(25)["volume"] = 500000
        first = self.row(self.run_analysis(), 25)
        self.assertAlmostEqual(first["first_baseline"], 19.5)
        self.assertAlmostEqual(first["first_volume"], 5000)
        self.assertAlmostEqual(first["first_ratio"], 5000 / 19.5)
        for di in range(26, 70):
            self.spike(di, range(16), 1000)
        later = self.row(self.run_analysis(), 25)
        for field in ("pattern", "first_baseline", "first_ratio", "price_state", "mask"):
            self.assertEqual(first[field], later[field])

    def test_timing_priority_masks_and_lunch_segments(self):
        scenarios = [(25, [0, 1], "early_only", "10000"),
                     (26, [0, 3, 14], "early_late", "11001"),
                     (27, [1, 8], "early_other", "10100"),
                     (28, [6, 7, 8], "midday_first", "00100"),
                     (29, [14, 15], "late_first", "00001"),
                     (30, [12], "other_first", "00010")]
        for di, slots, _, _ in scenarios:
            self.spike(di, slots)
        result = self.run_analysis()
        for di, slots, pattern, mask in scenarios:
            row = self.row(result, di)
            self.assertEqual(row["pattern"], pattern)
            self.assertEqual(row["mask"], mask)
            self.assertEqual(row["trigger_count"], len(slots))
        self.assertEqual(self.row(result, 28)["trigger_segments"], 1)
        self.assertEqual(self.row(result, 26)["trigger_segments"], 3)

    def test_price_states_reference_first_event_exclude_second_early_bar(self):
        for di in (25, 26, 27):
            self.spike(di, [0])
        # A 10:00 low below the first event low is outside the post-10:00 test.
        self.bar(25, 1)["low"] = self.bar(25, 0)["low"] - .5
        # A post-event close may fade intraday and recover by the close.
        self.bar(25, 3)["close"] -= .5
        self.bar(26, 15)["close"] -= .5
        # Broken takes precedence even if the final close recovers.
        self.bar(27, 8)["low"] -= .5
        result = self.run_analysis()
        held, faded, broken = (self.row(result, di) for di in (25, 26, 27))
        self.assertEqual(held["price_state"], "held")
        self.assertAlmostEqual(held["hold_fraction"], 13 / 14)
        self.assertFalse(held["break_event_low"])
        self.assertEqual(faded["price_state"], "faded")
        self.assertEqual(broken["price_state"], "broken")
        self.assertFalse(broken["close_below_event_low"])

    def test_missing_market_day_not_skipped_and_baseline_resets(self):
        self.spike(25, [0])
        self.omit_days.add(27)
        result = self.run_analysis()
        row = self.row(result, 25)
        self.assertIsNotNone(row["return_1"])
        self.assertEqual(row["target_2"], self.calendar[27])
        self.assertIsNone(row["return_2"])
        self.assertEqual(row["reason_2"], "future_missing_or_incomplete")
        dates = {row["date"] for row in result["rows"]}
        self.assertNotIn(self.calendar[47], dates)
        self.assertIn(self.calendar[48], dates)
        self.assertEqual(result["diagnostics"]["unobserved_calendar_days"], 1)

    def test_source_transition_requires_whole_baseline_and_blocks_future(self):
        self.spike(25, [0])
        for di in range(27, 70):
            for row in self.bars[self.calendar[di]]:
                row["source"] = "sina"
        result = self.run_analysis()
        event = self.row(result, 25)
        self.assertEqual(event["reason_2"], "future_source_change")
        self.assertIsNone(event["return_2"])
        dates = {row["date"] for row in result["rows"]}
        self.assertNotIn(self.calendar[46], dates)
        self.assertIn(self.calendar[47], dates)
        self.assertEqual(self.row(result, 47)["source"], "sina")

    def test_future_reference_mismatch_keeps_event_and_censors_whole_window(self):
        self.spike(25, [0])
        self.daily_overrides[27] = {"change": 5}
        result = self.run_analysis()
        row = self.row(result, 25)
        self.assertIsNotNone(row["return_1"])
        self.assertEqual(row["reason_2"], "future_reference_mismatch")
        self.assertIsNone(row["return_2"])
        self.assertIsNone(row["return_3"])
        self.assertIsNone(row["high_5"])
        self.assertEqual(self.row(result, 27)["quality"], "reference_mismatch")

    def test_horizons_use_d_close_and_window_extremes(self):
        result = self.run_analysis()
        row = self.row(result, 25)
        self.assertEqual(row["target_5"], self.calendar[30])
        self.assertAlmostEqual(row["return_5"], (103 / 102.5 - 1) * 100)
        self.assertAlmostEqual(row["high_5"], (104 / 102.5 - 1) * 100)
        self.assertAlmostEqual(row["low_5"], (101.6 / 102.5 - 1) * 100)
        self.assertAlmostEqual(row["next_open_return"], (102.6 / 102.5 - 1) * 100)
        last = self.row(result, 69)
        self.assertEqual(last["reason_1"], "end_of_calendar")
        self.assertIsNone(last["return_1"])
        self.assertIsNone(last["target_1"])
        self.assertAlmostEqual(row["prior5"], (102.4 / 101.9 - 1) * 100)
        self.assertAlmostEqual(row["prior20"], (102.4 / 100.4 - 1) * 100)

    def test_final_bar_has_no_fictitious_post_event_metrics(self):
        self.spike(25, [15])
        row = self.row(self.run_analysis(), 25)
        self.assertEqual(row["pattern"], "late_first")
        self.assertEqual(row["price_state"], "unobservable")
        self.assertIsNone(row["event_to_close"])
        self.assertIsNone(row["hold_fraction"])
        self.assertIsNone(row["break_event_low"])

    def test_auction_volume_excluded_and_schema_finite(self):
        self.spike(25, [0])
        auction = dict(self.bar(25))
        auction.update(time=self.calendar[25] + " 09:30:00", volume=10 ** 10)
        self.extra_bars.append(auction)
        result = self.run_analysis(thresholds=(1.5, 2.0, 3.0))
        row = self.row(result, 25)
        self.assertAlmostEqual(row["day_volume"], 175)
        self.assertAlmostEqual(row["early_volume_share"], 35 / 175)
        self.assertAlmostEqual(row["late_volume_share"], 20 / 175)
        self.assertEqual(self.row(result, 25, 3)["pattern"], "none")
        for row in result["rows"]:
            self.assertEqual(set(row), set(OUTPUT_FIELDS))
            self.assertTrue(all(math.isfinite(value) for value in row.values() if isinstance(value, float)))
        json.dumps(result, allow_nan=False)

    def test_zero_baseline_invalid_bar_and_adjustment_exclusions(self):
        for di in range(25):
            self.bar(di, 0)["volume"] = 0
        self.bar(30, 3)["volume"] = -1
        self.omit_slots.add((55, 5))
        result = self.run_analysis()
        exclusions = result["diagnostics"]["exclusions"]
        self.assertGreater(exclusions["zero_or_invalid_volume_baseline"], 0)
        self.assertEqual(exclusions["conflict_or_invalid"], 1)
        self.assertEqual(exclusions["incomplete_regular_slots"], 1)
        self.adjust = "qfq"
        result = self.run_analysis()
        self.assertEqual(result["rows"], [])
        self.assertGreater(result["diagnostics"]["exclusions"]["adjusted_minutes"], 0)

    def test_repeat5_and_streak_use_calendar_days(self):
        self.spike(24, [0])
        self.spike(25, [0])
        self.spike(28, [0])
        result = self.run_analysis()
        self.assertEqual(self.row(result, 25)["repeat5"], 1)
        self.assertEqual(self.row(result, 25)["streak"], 2)
        self.assertEqual(self.row(result, 28)["repeat5"], 2)
        self.assertEqual(self.row(result, 28)["streak"], 1)

    def test_conflicting_duplicate_excluded_identical_duplicate_allowed(self):
        self.extra_bars.append(dict(self.bar(25, 0)))
        conflict = dict(self.bar(26, 0))
        conflict["volume"] *= 2
        self.extra_bars.append(conflict)
        result = self.run_analysis()
        self.assertEqual(result["diagnostics"]["duplicate_bars"], 1)
        self.assertEqual(result["diagnostics"]["conflicting_bars"], 1)
        self.row(result, 25)
        self.assertFalse(any(row["date"] == self.calendar[26] for row in result["rows"]))

    def test_mismatched_auction_basis_censors_prices_preserves_regular_event(self):
        self.spike(25, [0])
        auction = dict(self.bar(26))
        auction.update(time=self.calendar[26] + " 09:30:00", source="sina")
        self.extra_bars.append(auction)
        result = self.run_analysis()
        self.assertEqual(self.row(result, 26)["quality"], "auction_basis_mismatch")
        self.assertEqual(self.row(result, 25)["reason_1"], "future_auction_basis_mismatch")
        self.assertEqual(self.row(result, 25)["pattern"], "early_only")

    def test_empty_calendar_and_invalid_parameters(self):
        self.assertEqual(analyze_stock("002624", [], [], [])["rows"], [])
        for kwargs in ({"thresholds": (0,)}, {"thresholds": (2, 2)}, {"baseline": 0}):
            with self.assertRaises(ValueError):
                analyze_stock("002624", [], [], self.calendar, **kwargs)
        with self.assertRaises(ValueError):
            analyze_stock("002624", [], [], self.calendar[::-1])


if __name__ == "__main__":
    unittest.main()
