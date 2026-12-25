import math
import unittest

from app.indicators import daily_indicators, ema, finite_number, sma, wilder_rsi


class IndicatorTests(unittest.TestCase):
    def test_simple_moving_average_warmup_and_valid_samples(self):
        self.assertEqual(sma([1, 2, 3, 4, 5], 3), [None, None, 2, 3, 4])
        self.assertEqual(sma([1, None, 3, 5, float("nan"), 7], 2),
                         [None, None, 2, 4, None, 6])

    def test_ema_seeds_from_simple_average(self):
        self.assertEqual(ema([1, 2, 3, 4, 5], 3), [None, None, 2, 3, 4])
        self.assertEqual(ema([None, 1, 2, 3, None, 5], 3),
                         [None, None, None, 2, None, 3.5])

    def test_triple_ema_warmup_and_hand_calculated_trix(self):
        rows = [{"close": value, "volume": value * 10} for value in range(1, 11)]
        result = daily_indicators(rows, trix_period=2, signal_period=2)
        self.assertEqual(result["trix"][:4], [None] * 4)
        # The third EMA is 2.5 on day 4 and 3.5 on day 5.
        self.assertAlmostEqual(result["trix"][4], 40)
        self.assertAlmostEqual(result["trix"][5], 100 / 3.5)
        self.assertIsNone(result["trma"][4])
        self.assertAlmostEqual(result["trma"][5], (40 + 100 / 3.5) / 2)
        self.assertEqual(result["ma5"][4], 3)
        self.assertEqual(result["vma5"][4], 30)

    def test_default_trix_warmup_and_constant_prices(self):
        rows = [{"close": 10, "volume": 100} for _ in range(60)]
        result = daily_indicators(rows)
        self.assertEqual(result["trix"][:34], [None] * 34)
        self.assertEqual(result["trix"][34:], [0] * 26)
        self.assertEqual(result["trma"][:53], [None] * 53)
        self.assertEqual(result["trma"][53:], [0] * 7)
        self.assertTrue(all(len(values) == 60 for values in result.values()))

    def test_indicators_prefix_never_depends_on_future_rows(self):
        rows = [{"close": 10 + (n % 11) / 10, "volume": n + 1} for n in range(90)]
        earlier = daily_indicators(rows[:65])
        later = daily_indicators(rows)
        for name in earlier:
            self.assertEqual(earlier[name], later[name][:65], name)

    def test_wilder_rsi_seed_and_smoothing(self):
        result = wilder_rsi([10, 12, 11, 14, 13], 2)
        self.assertEqual(result[:2], [None, None])
        self.assertAlmostEqual(result[2], 100 * 1 / 1.5)
        self.assertAlmostEqual(result[3], 100 * 2 / 2.25)
        self.assertAlmostEqual(result[4], 100 * 1 / 1.625)

    def test_rsi_flat_up_down_and_leading_missing(self):
        self.assertEqual(wilder_rsi([8] * 4, 2), [None, None, 50, 50])
        self.assertEqual(wilder_rsi([8, 9, 10, 11], 2), [None, None, 100, 100])
        self.assertEqual(wilder_rsi([8, 7, 6, 5], 2), [None, None, 0, 0])
        self.assertEqual(wilder_rsi([None, None, 8, 9, 10], 2),
                         [None, None, None, None, 100])

    def test_invalid_periods_and_nonfinite_numbers(self):
        for function in (sma, ema, wilder_rsi):
            for period in (0, -1, 1.5, True):
                with self.subTest(function=function.__name__, period=period):
                    with self.assertRaises(ValueError):
                        function([1, 2, 3], period)
        for value in (None, True, float("inf"), float("nan"), "bad"):
            self.assertIsNone(finite_number(value))
        result = daily_indicators([{"close": 0, "volume": 0}] * 60)
        self.assertTrue(all(value is None or math.isfinite(value)
                            for values in result.values() for value in values))


if __name__ == "__main__":
    unittest.main()
