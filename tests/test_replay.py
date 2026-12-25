import json
import unittest

from app.indicators import wilder_rsi
from app.replay import ReplaySession, parse_time, trading_x


class FakeClock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def tick(time, price=10, volume=1, side="neutral", sequence=0):
    return {"time": time, "seconds": parse_time(time), "price": price,
            "volume": volume, "side": side, "sequence": sequence}


def rows(close=10, change=0):
    return [{"date": "2025-08-29", "close": 10},
            {"date": "2025-09-01", "open": 10, "high": 12, "low": 9,
             "close": close, "volume": 8, "amount": 8001, "change": change}]


class ReplayTests(unittest.TestCase):
    def make(self, ticks=None, daily=None):
        self.clock = FakeClock()
        if ticks is None:
            ticks = [tick("09:25:00", 10, 2, "buy"),
                     tick("09:30:00", 11, 3, "sell"),
                     tick("09:30:00", 9, 1, "neutral", 1),
                     tick("13:00:00", 12, 1, "buy"),
                     tick("15:00:00", 10, 1, "sell")]
        return ReplaySession("002624", "2025-09-01", "测试", ticks,
                             rows() if daily is None else daily, clock=self.clock)

    def assert_same_data(self, left, right):
        for key in ("time", "cursor", "summary", "points", "minutes", "trades", "comparison"):
            self.assertEqual(left[key], right[key], key)

    def test_initial_frame_contains_no_future_prices(self):
        session = self.make()
        frame = session.frame()
        self.assertEqual(frame["cursor"], 0)
        self.assertEqual(frame["status"], "paused")
        self.assertEqual(frame["time"], "09:25:00")
        self.assertEqual(frame["summary"]["volume"], 0)
        for key in ("open", "high", "low", "close", "average", "change", "change_pct"):
            self.assertIsNone(frame["summary"][key])
        self.assertEqual(frame["points"], [])
        self.assertEqual(frame["trades"], [])
        self.assertEqual(frame["minutes"], [])
        self.assertIsNone(frame["comparison"])

    def test_single_step_duplicate_seconds_stable_order_and_backtracking(self):
        session = self.make()
        first = session.control("step", 1)
        second = session.control("step", 1)
        self.assertEqual(second["cursor"], 2)
        self.assertEqual(second["summary"]["low"], 10)
        self.assertEqual(second["trades"][0]["price"], 11)
        self.assertEqual(second["summary"]["volume"], 5)
        third = session.control("step", 1)
        self.assertEqual(third["time"], second["time"])
        self.assertEqual(third["cursor"], 3)
        self.assertEqual(third["summary"]["low"], 9)
        self.assertEqual(third["summary"]["volume"], 6)
        self.assert_same_data(second, session.control("step", -1))
        self.assert_same_data(first, session.control("step", -1))
        self.assertEqual(session.control("step", -1)["cursor"], 0)
        self.assertEqual(session.control("step", -1)["cursor"], 0)

    def test_decimal_volume_amount_and_vwap(self):
        session = self.make([tick("09:30:00", "10.1", "0.1"),
                             tick("09:30:01", "10.2", "0.2")])
        frame = session.control("end")
        self.assertEqual(frame["summary"]["volume"], 0.3)
        self.assertEqual(frame["summary"]["amount"], 305)
        self.assertAlmostEqual(frame["summary"]["average"], 305 / 30)
        self.assertEqual(frame["minutes"][-1]["volume"], 0.3)
        self.assertEqual(frame["points"][0]["average"], 10.1)

    def test_zero_volume_has_no_average_and_all_output_is_finite_json(self):
        session = self.make([tick("09:30:00", 10, 0)])
        frame = session.control("end")
        self.assertIsNone(frame["summary"]["average"])
        self.assertEqual(frame["summary"]["amount"], 0)
        json.dumps(frame, allow_nan=False)

    def test_clock_is_time_based_pause_resume_and_speed_change(self):
        session = self.make()
        session.control("speed", 1)
        self.assertEqual(session.control("play")["cursor"], 0)
        self.clock.advance(120)
        frame = session.frame()
        self.assertEqual(frame["time"], "09:27:00")
        self.assertEqual(frame["cursor"], 1)
        paused = session.control("pause")
        self.clock.advance(999)
        self.assert_same_data(paused, session.frame())
        session.control("play")
        self.clock.advance(60)
        changed = session.control("speed", 5)
        self.assertEqual(changed["time"], "09:28:00")
        self.clock.advance(24)
        frame = session.frame()
        self.assertEqual(frame["time"], "09:30:00")
        self.assertEqual(frame["cursor"], 3)
        self.assertEqual(frame["summary"]["volume"], 6)
        self.assertEqual(session.last_access, self.clock.value)

    def test_lunch_jump_does_not_show_afternoon_at_morning_endpoint(self):
        session = self.make([tick("11:29:59", 10), tick("11:30:00", 11),
                             tick("13:00:00", 12), tick("15:00:00", 13)])
        session.control("seek", "11:29:59")
        session.control("speed", 1)
        session.control("play")
        self.clock.advance(1)
        frame = session.frame()
        self.assertEqual(frame["time"], "11:30:00")
        self.assertEqual(frame["cursor"], 2)
        self.assertEqual(frame["summary"]["high"], 11)
        self.assertFalse(any(row["time"] >= "13:00" for row in frame["minutes"]))
        self.clock.advance(1)
        frame = session.frame()
        self.assertEqual(frame["time"], "13:00:01")
        self.assertEqual(frame["cursor"], 3)

    def test_last_record_at_afternoon_start_finishes(self):
        session = self.make([tick("11:30:00", 10), tick("13:00:00", 12)])
        session.control("seek", "11:29:59")
        session.control("speed", 1)
        session.control("play")
        self.clock.advance(1)
        frame = session.frame()
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(frame["time"], "13:00:00")
        self.assertEqual(frame["cursor"], 2)

    def test_minute_endpoints_and_no_lunch_bars(self):
        session = self.make([tick("09:25:00", 10, 2, "buy"),
                             tick("11:29:30", 11, 3, "buy"),
                             tick("11:30:00", 12, 4, "sell"),
                             tick("13:00:00", 13, 5, "neutral"),
                             tick("14:59:59", 14, 6, "sell"),
                             tick("15:00:00", 15, 7, "buy")])
        frame = session.control("end")
        minutes = {row["time"]: row for row in frame["minutes"]}
        self.assertEqual(len(minutes), 241)
        self.assertEqual(minutes["11:29"]["volume"], 7)
        self.assertEqual(minutes["11:29"]["buy"], 3)
        self.assertEqual(minutes["11:29"]["sell"], 4)
        self.assertEqual(minutes["14:59"]["volume"], 13)
        self.assertEqual(minutes["14:59"]["close"], 15)
        self.assertNotIn("11:30", minutes)
        self.assertNotIn("12:00", minutes)
        self.assertNotIn("15:00", minutes)
        self.assertEqual(sum(row["volume"] for row in frame["minutes"]),
                         frame["summary"]["volume"])
        self.assertEqual(frame["trades"][0]["time"], "15:00:00")

    def test_no_trade_minute_advances_with_clock_and_rsi_warms_up(self):
        session = self.make([tick("09:25:00", 10), tick("10:00:00", 11)])
        session.control("seek", "09:30:00")
        session.control("speed", 60)
        session.control("play")
        self.clock.advance(6)
        frame = session.frame()
        self.assertEqual(frame["cursor"], 1)
        self.assertEqual(frame["time"], "09:36:00")
        self.assertEqual(frame["minutes"][-1]["time"], "09:36")
        self.assertEqual(frame["minutes"][-1]["volume"], 0)
        self.assertEqual(frame["minutes"][-1]["close"], 10)
        self.assertEqual(frame["minutes"][-1]["rsi6"], 50)
        self.assertIsNone(frame["minutes"][0]["rsi6"])
        self.assertEqual(len(frame["points"]), 1)
        session.control("pause")
        same = session.control("seek", "09:36:00")
        self.assert_same_data(frame, same)

    def test_minutes_before_first_observation_have_null_closes(self):
        session = self.make([tick("09:33:00", 10), tick("10:00:00", 12)])
        frame = session.control("seek", "09:32:00")
        self.assertEqual(frame["cursor"], 0)
        self.assertEqual(len(frame["minutes"]), 3)
        self.assertTrue(all(row["close"] is None for row in frame["minutes"]))
        self.assertTrue(all(row["rsi6"] is None for row in frame["minutes"]))

    def test_current_minute_rsi_recalculates_without_extra_smoothing(self):
        prices = [10, 11, 10, 12, 11, 13, 12]
        records = [tick("09:%02d:00" % (30 + n), price) for n, price in enumerate(prices)]
        records += [tick("09:36:30", 14), tick("15:00:00", 10)]
        session = self.make(records)
        earlier = session.control("seek", "09:36:00")
        updated = session.control("seek", "09:36:30")
        self.assertAlmostEqual(earlier["minutes"][-1]["rsi6"], wilder_rsi(prices, 6)[-1])
        self.assertAlmostEqual(updated["minutes"][-1]["rsi6"],
                               wilder_rsi(prices[:-1] + [14], 6)[-1])
        self.assertEqual(len(earlier["minutes"]), len(updated["minutes"]))
        self.assert_same_data(earlier, session.control("seek", "09:36:00"))

    def test_seek_rewind_and_reset_remove_all_future_data(self):
        session = self.make()
        morning = session.control("seek", "09:30:00")
        end = session.control("end")
        self.assertEqual(end["status"], "completed")
        self.assertIsNotNone(end["comparison"])
        self.assertEqual(end["summary"]["high"], 12)
        rewind = session.control("seek", "09:30:00")
        self.assert_same_data(morning, rewind)
        self.assertIsNone(rewind["comparison"])
        self.assertTrue(all(point["time"] <= rewind["time"] for point in rewind["points"]))
        reset = session.control("reset")
        self.assertEqual(reset["cursor"], 0)
        self.assertEqual(reset["points"], [])
        self.assertEqual(reset["minutes"], [])
        self.assertIsNone(reset["comparison"])

    def test_completed_play_restarts_and_progress_uses_trading_clock(self):
        session = self.make()
        frame = session.control("progress", 0.5)
        self.assertEqual(frame["time"], "11:27:30")
        self.assertEqual(frame["progress"], 0.5)
        frame = session.control("progress", 1)
        self.assertEqual(frame["status"], "completed")
        self.assertEqual(frame["time"], "15:00:00")
        frame = session.control("play")
        self.assertEqual(frame["status"], "playing")
        self.assertEqual(frame["cursor"], 0)
        self.assertIsNone(frame["comparison"])
        frame = session.control("progress", 0)
        self.assertEqual(frame["status"], "paused")
        self.assertEqual(frame["cursor"], 0)

    def test_pre_and_post_records_preserve_axis_and_are_not_rsi_minutes(self):
        session = self.make([tick("09:20:00", 10), tick("09:25:00", 11),
                             tick("09:30:00", 12), tick("15:01:00", 13)])
        frame = session.control("end")
        self.assertEqual(frame["axis"]["min"], -5)
        self.assertEqual(frame["axis"]["max"], 246)
        self.assertEqual(frame["summary"]["volume"], 4)
        extras = [row for row in frame["minutes"] if row["phase"] != "continuous"]
        self.assertEqual([row["phase"] for row in extras], ["pre", "pre", "post"])
        self.assertTrue(all(row["rsi6"] is None for row in extras))
        self.assertEqual(len([row for row in frame["minutes"] if row["phase"] == "continuous"]), 240)

    def test_unusual_lunch_record_is_retained_in_time_order(self):
        session = self.make([tick("11:30:00", 10), tick("12:00:00", 11),
                             tick("13:00:00", 12), tick("15:00:00", 13)])
        session.control("seek", "11:59:59")
        session.control("speed", 1)
        session.control("play")
        self.clock.advance(1)
        frame = session.frame()
        self.assertEqual(frame["time"], "12:00:00")
        self.assertEqual(frame["cursor"], 2)
        self.assertEqual(frame["trades"][0]["phase"], "lunch")
        self.assertTrue(any("午休" in warning for warning in frame["warnings"]))
        self.assertEqual([point["x"] for point in frame["points"]], [125, 155])
        self.assertEqual(frame["minutes"][-1]["x"], 155)
        self.assertEqual(frame["axis"]["max"], 335)
        self.assertEqual(frame["axis"]["ticks"],
                         [[0, "09:25"], [5, "09:30"], [125, "11:30"], [215, "13:00"], [335, "15:00"]])
        end = session.control("end")
        self.assertEqual([point["x"] for point in end["points"]], [125, 155, 215, 335])

    def test_reference_uses_previous_trading_row_and_conflicts_disable_percent(self):
        session = self.make(daily=[{"date": "2025-08-01", "close": 10}] + rows()[1:])
        frame = session.control("step", 1)
        self.assertEqual(frame["reference"], 10)
        self.assertEqual(frame["summary"]["change_pct"], 0)
        conflict = self.make(daily=rows(close=10, change=1)).control("end")
        self.assertIsNone(conflict["reference"])
        self.assertIsNone(conflict["summary"]["change"])
        self.assertIsNone(conflict["summary"]["change_pct"])
        self.assertIsNotNone(conflict["summary"]["average"])
        missing = self.make(daily=rows()[1:]).control("end")
        self.assertIsNone(missing["reference"])

    def test_comparison_only_at_end_with_signed_differences(self):
        session = self.make()
        self.assertIsNone(session.control("step", 1)["comparison"])
        frame = session.control("end")
        self.assertEqual(frame["comparison"]["historical"]["amount"], 8001)
        differences = {row["field"]: row for row in frame["comparison"]["differences"]}
        self.assertEqual(frame["summary"]["amount"], 8400)
        self.assertEqual(differences["amount"]["difference"], 399)
        self.assertNotIn("volume", differences)
        self.assertIsNone(session.control("step", -1)["comparison"])

    def test_invalid_controls_do_not_mutate_running_session(self):
        session = self.make()
        session.control("play")
        before = (session._cursor, session._time, session._status, session._speed,
                  session._version, session._anchor, session.last_access)
        self.clock.advance(5)
        for action, value in (("unknown", None), ("speed", 2), ("speed", True),
                              ("step", 0), ("step", True), ("seek", "9:30:00"),
                              ("seek", "25:00:00"), ("seek", "09:00:00"),
                              ("progress", -1), ("progress", 2),
                              ("progress", float("nan")), ("progress", True)):
            with self.subTest(action=action, value=value):
                with self.assertRaises(ValueError):
                    session.control(action, value)
                after = (session._cursor, session._time, session._status, session._speed,
                         session._version, session._anchor, session.last_access)
                self.assertEqual(before, after)
        self.assertEqual(session.frame()["time"], "09:25:50")

    def test_returned_snapshots_cannot_mutate_session(self):
        session = self.make()
        frame = session.control("step", 1)
        frame["summary"]["close"] = 999
        frame["points"][0]["price"] = 999
        frame["warnings"].append("injected")
        again = session.frame()
        self.assertEqual(again["summary"]["close"], 10)
        self.assertEqual(again["points"][0]["price"], 10)
        self.assertNotIn("injected", again["warnings"])

    def test_trade_table_is_newest_first_and_limited_to_eighty(self):
        session = self.make([tick("09:30:00", 10 + n / 100, 1, sequence=n)
                             for n in range(100)])
        frame = session.control("end")
        self.assertEqual(len(frame["points"]), 100)
        self.assertEqual(len(frame["trades"]), 80)
        self.assertEqual(frame["trades"][0]["price"], 10.99)
        self.assertEqual(frame["trades"][-1]["price"], 10.2)

    def test_empty_or_invalid_ticks_are_rejected(self):
        for records in ([], [tick("09:30:00", 0)], [tick("09:30:00", 10, -1)],
                        [tick("09:30:00", float("nan"))]):
            with self.assertRaises(ValueError):
                self.make(records)

    def test_axis_coordinates_and_time_validation(self):
        self.assertEqual([trading_x(parse_time(value)) for value in
                          ("09:25:00", "09:30:00", "11:30:00", "13:00:00", "15:00:00")],
                         [0, 5, 125, 125, 245])
        for value in ("24:00:00", "12:60:00", "12:00:60", "12:00", None):
            with self.assertRaises(ValueError):
                parse_time(value)


if __name__ == "__main__":
    unittest.main()
