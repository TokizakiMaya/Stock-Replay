"""Check predeclared return horizons on identical eligible stock-day cohorts."""

import argparse
import json
import sqlite3
import time
from pathlib import Path

import numpy as np

from summarize_analysis01 import (HORIZONS, clean_json, daily_contrast, group_masks,
                                  load_calendar, load_frame, scope_specs,
                                  valid_outcome, write_csv)


COMPARISONS = (("early_only", "late_first"),
               ("early_only_held", "early_only_broken"),
               ("midday_first", "late_first"))


def run(database, output, calendar_path=None, repetitions=500):
    started = time.perf_counter()
    database, output = Path(database).resolve(), Path(output)
    output.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        sources = [row[0] for row in connection.execute(
            "SELECT DISTINCT source FROM observations ORDER BY source") if row[0]]
        frame = load_frame(connection, 2.0, {source: i + 1 for i, source in enumerate(sources)})
    finally:
        connection.close()
    calendar, calendar_kind = load_calendar(calendar_path or database.parent / "calendar.json", frame)
    rows = []
    for scope, start, stop, end in scope_specs(frame):
        if scope not in ("discovery", "validation", "followup"):
            continue
        subset = frame.loc[(frame.day >= start) & (frame.day <= stop)]
        if subset.empty:
            continue
        complete = np.ones(len(subset), dtype=bool)
        for horizon in HORIZONS:
            complete &= valid_outcome(subset, horizon, end)
        groups = group_masks(subset, detailed=False)
        cal = [day for day in calendar if start <= day <= stop]
        print("Fixed cohort {}: {}/{} rows".format(scope, int(complete.sum()), len(subset)), flush=True)
        for group_a, group_b in COMPARISONS:
            baseline_a, baseline_b = int(groups[group_a].sum()), int(groups[group_b].sum())
            for horizon in (1, 5, 10):
                result = daily_contrast(subset, groups[group_a], groups[group_b], horizon,
                                        complete, cal, repetitions=repetitions)
                rows.append({"scope": scope, "source": "all", "threshold": 2.0,
                             "cohort": "all_horizons_complete", "group_a": group_a,
                             "group_b": group_b, "horizon": horizon,
                             "group_rows_a": baseline_a, "group_rows_b": baseline_b,
                             "cohort_coverage_a_pct": result["n_a"] / baseline_a * 100 if baseline_a else 0,
                             "cohort_coverage_b_pct": result["n_b"] / baseline_b * 100 if baseline_b else 0,
                             **result})
    write_csv(output / "fixed_cohort_contrasts.csv", rows)
    report = {"schema_version": 1, "database": str(database), "threshold": 2.0,
              "difference_unit": "percentage_points", "calendar_kind": calendar_kind,
              "cohort": "Same stock-days having valid D+1/2/3/5/10 outcomes, with partition-end purging",
              "bootstrap": {"method": "circular moving calendar blocks of paired-date differences",
                            "block_days": 20, "repetitions": repetitions, "seed": 20261224},
              "limitations": "Complete-case selection can remain nonrandom; no causal interpretation or external benchmark.",
              "contrasts": rows, "elapsed_seconds": round(time.perf_counter() - started, 3)}
    (output / "fixed_cohort_contrasts.json").write_text(
        json.dumps(clean_json(report), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({"rows": len(rows), "seconds": report["elapsed_seconds"]}), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description="分析1：所有期限共同样本稳健性")
    parser.add_argument("--database", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--calendar")
    parser.add_argument("--bootstrap-repetitions", type=int, default=500)
    args = parser.parse_args()
    if args.bootstrap_repetitions < 20:
        parser.error("bootstrap repetitions must be at least 20")
    run(args.database, args.output, args.calendar, args.bootstrap_repetitions)


if __name__ == "__main__":
    main()
