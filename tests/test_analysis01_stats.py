"""Small independently interpretable statistical fixtures for the volume study."""

import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

SPEC = importlib.util.spec_from_file_location("analysis01_statistics", Path(__file__).resolve().parents[1] / "scripts" / "summarize_analysis01.py")
stats = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stats)


def fixture(rows):
    result = []
    for row in rows:
        record = dict(code=1, source=1, day=20250601, pattern=1, price_state=1,
                      first_direction=1, decay=1, prior20=1.0, first_ratio=2.5,
                      repeat5=0, streak=1, event_to_close=0.2, day_return=0.3,
                      next_open_return=0.4)
        for h in stats.HORIZONS:
            record["return_{}".format(h)] = float(h)
            record["target_{}".format(h)] = 20250601 + h
        record.update(row)
        result.append(record)
    return pd.DataFrame(result)


class AnalysisStatisticsTests(unittest.TestCase):
    def test_missing_is_not_zero_and_positive_has_zero_denominator(self):
        result = stats.distribution([np.nan, -2, 0, 4])
        self.assertEqual(result["n"], 3)
        self.assertAlmostEqual(result["mean"], 2 / 3)
        self.assertEqual(result["median"], 0)
        self.assertAlmostEqual(result["positive_pct"], 100 / 3)
        self.assertIsNone(stats.distribution([np.nan])["mean"])

    def test_return_window_must_not_cross_validation_boundary(self):
        frame = fixture([dict(day=20251230, return_1=8, target_1=20251231),
                         dict(day=20251231, return_1=100, target_1=20260102),
                         dict(day=20251229, return_1=np.nan, target_1=20251230)])
        self.assertEqual(stats.valid_outcome(frame, 1, 20251231).tolist(), [True, False, False])
        self.assertEqual(stats.valid_outcome(frame, 1).tolist(), [True, True, False])

    def test_group_rules_are_explicit_and_exclusive(self):
        frame = fixture([dict(price_state=1, decay=1), dict(price_state=2, decay=0),
                         dict(price_state=3, decay=1), dict(pattern=5, price_state=0)])
        groups = stats.group_masks(frame)
        self.assertEqual(groups["early_only"].sum(), 3)
        self.assertEqual(groups["early_only_held_decay"].tolist(), [True, False, False, False])
        self.assertEqual(groups["early_only_faded_no_decay"].sum(), 1)
        self.assertEqual(groups["late_first"].sum(), 1)

    def test_same_date_difference_not_event_weighted_difference(self):
        # Day1: A=10 from 3 rows, B=0; Day2: A=0, B=2. Equal-day diff=(10-2)/2=4.
        frame = fixture([dict(day=20250601, return_1=10), dict(day=20250601, return_1=10),
                         dict(day=20250601, return_1=10), dict(day=20250601, pattern=5, return_1=0),
                         dict(day=20250602, return_1=0), dict(day=20250602, pattern=5, return_1=2),
                         dict(day=20250603, return_1=500)])
        groups = stats.group_masks(frame)
        result = stats.daily_contrast(frame, groups["early_only"], groups["late_first"], 1,
                                     np.ones(len(frame), dtype=bool), [20250601, 20250602, 20250603])
        self.assertEqual(result["difference_pp"], 4)
        self.assertEqual(result["paired_days"], 2)
        self.assertIsNone(result["ci_low_pp"])

    def test_block_resampling_is_reproducible_and_preserves_constant(self):
        data = np.full(120, 2.5)
        data[[5, 20, 60]] = np.nan
        result = stats.block_bootstrap(data, repetitions=80)
        self.assertEqual(result["estimate"], 2.5)
        self.assertEqual(result["ci_low"], 2.5)
        self.assertEqual(result["ci_high"], 2.5)
        series = np.arange(120, dtype=float)
        self.assertEqual(stats.block_bootstrap(series, repetitions=80), stats.block_bootstrap(series, repetitions=80))

    def test_matching_never_uses_future_returns_and_reports_dropped_rows(self):
        frame = fixture([dict(code=1, return_1=8), dict(code=1, pattern=5, return_1=2),
                         dict(code=2, return_1=100), dict(code=2, pattern=5, prior20=20, return_1=-100),
                         dict(code=3, return_1=50)])
        groups = stats.group_masks(frame)
        first = stats.matched_contrast(frame, groups["early_only"], groups["late_first"], 1,
                                      np.ones(len(frame), dtype=bool))
        self.assertEqual(first["overlap_a"], 1)
        self.assertEqual(first["overlap_b"], 1)
        self.assertEqual(first["difference_pp"], 6)
        self.assertAlmostEqual(first["coverage_a_pct"], 100 / 3)
        frame.loc[:, "return_1"] *= -100
        second = stats.matched_contrast(frame, groups["early_only"], groups["late_first"], 1,
                                       np.ones(len(frame), dtype=bool))
        self.assertEqual(first["overlap_a"], second["overlap_a"])
        self.assertEqual(first["overlap_strata"], second["overlap_strata"])
        self.assertEqual(second["difference_pp"], -600)

    def test_matched_missing_outcomes_reduce_coverage_not_become_zero(self):
        frame = fixture([dict(code=1, return_1=8), dict(code=1, pattern=5, return_1=2),
                         dict(code=2, return_1=100), dict(code=2, pattern=5, return_1=np.nan)])
        groups = stats.group_masks(frame)
        result = stats.matched_contrast(frame, groups["early_only"], groups["late_first"], 1,
                                       np.isfinite(frame.return_1.to_numpy()))
        self.assertEqual(result["overlap_a"], 2)
        self.assertEqual(result["difference_pp"], 6)
        self.assertEqual(result["a_weight_with_both_outcomes_pct"], 50)

    def test_one_sided_match_has_no_common_support(self):
        frame = fixture([dict(return_1=8), dict(return_1=2)])
        groups = stats.group_masks(frame)
        result = stats.matched_contrast(frame, groups["early_only"], groups["late_first"], 1,
                                       np.ones(len(frame), dtype=bool))
        self.assertEqual(result["overlap_a"], 0)
        self.assertEqual(result["overlap_b"], 0)
        self.assertIsNone(result["difference_pp"])

    def test_intraday_and_next_open_use_distinct_boundaries(self):
        frame = fixture([dict(day=20251230, target_1=20251231, event_to_close=2, next_open_return=1),
                         dict(day=20251231, target_1=20260102, event_to_close=4, next_open_return=99),
                         dict(day=20251229, target_1=20251230, event_to_close=np.nan, next_open_return=np.nan)])
        rows = []
        stats.summarize_intraday(frame, stats.group_masks(frame), "validation", "all", 2.0,
                                20251231, rows)
        all_rows = {row["metric"]: row for row in rows if row["group"] == "all"}
        self.assertEqual(all_rows["event_to_close"]["n"], 2)
        self.assertEqual(all_rows["event_to_close"]["mean"], 3)
        self.assertEqual(all_rows["next_open_return"]["n"], 1)
        self.assertEqual(all_rows["next_open_return"]["mean"], 1)

    def test_sql_categorical_load_and_export_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "observations.sqlite"
            frame = fixture([dict(), dict(pattern=5)])
            frame["date"] = "2025-06-01"
            frame["threshold"], frame["eligible"] = 2.0, 1
            frame["source"], frame["first_direction"], frame["price_state"] = "tick", "up", "held"
            frame["pattern"] = ["early_only", "late_first"]
            frame["code"] = ["000001", "000002"]
            frame["quality"] = ["verified", "ohl_mismatch"]
            for h in stats.HORIZONS:
                frame["target_{}".format(h)] = "2025-06-{:02d}".format(1 + h)
                frame["reason_{}".format(h)] = ["ok", "current_ohl_mismatch"]
            with sqlite3.connect(database) as conn:
                frame.drop(columns=["day"]).to_sql("observations", conn, index=False)
            conn.close()
            output = root / "out"
            report = stats.run(database, output, repetitions=20)
            self.assertTrue((output / "summary.csv").is_file())
            self.assertTrue((output / "matched.csv").is_file())
            self.assertTrue((output / "intraday.csv").is_file())
            self.assertTrue((output / "quality_by_year_source.csv").is_file())
            parsed = json.loads((output / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(parsed["return_unit"], "percent")
            self.assertEqual(report["diagnostics"][0]["rows"], 2)
            quality = [row for row in report["quality_by_year_source"]
                       if row["category"] == "quality_eligible" and row["reason"] == "verified"]
            self.assertEqual(quality[0]["rows"], 1)
            self.assertEqual(quality[0]["share_pct"], 50)
            self.assertTrue(any(row["scope"] == "validation" for row in parsed["summaries"]))


if __name__ == "__main__":
    unittest.main()
