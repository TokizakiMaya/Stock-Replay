"""Reproduce the small-stock local data audit and derived market calendar.

Reads source files only. The default evidence file is consumed by run_analysis01.
Use a new output file while a research run is active: the run manifest records
the complete calendar-file hash, including audit metadata.
"""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, time, timezone
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import statistics
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE = Path(r"D:\work\python_work\stock_tool")
DEFAULT_CODES = (
    "000001", "000002", "000333", "000651", "002415", "002624",
    "600000", "600036", "600519", "600887", "601318", "601398",
)
SLOTS = (
    "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
    "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00",
)
RAW_CHECKS = (
    ("2023", "2023-02", "20230203", "000001"),
    ("2024", "2024-09", "20240927", "600036"),
    ("2025", "2025-09", "20250901", "002624"),
)


def fingerprint(path, raw=None):
    raw = path.read_bytes() if raw is None else raw
    stat = path.stat()
    return {
        "path": str(path), "bytes": len(raw),
        "mtime_utc": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def iso_day(value):
    value = str(value)
    if len(value) == 8 and value.isdigit():
        value = value[:4] + "-" + value[4:6] + "-" + value[6:]
    return date.fromisoformat(value).isoformat()


def percentile(values, fraction):
    """Lower order statistic; retained for reproducibility of the initial audit."""
    ordered = sorted(values)
    return ordered[int((len(ordered) - 1) * fraction)] if ordered else None


def load_sample(base, codes):
    files, daily_by, minute_by, duplicates = [], {}, {}, {}
    daily_support, minute_support = defaultdict(set), defaultdict(set)
    for code in codes:
        daily, minute, duplicate = {}, defaultdict(dict), Counter()
        for kind in ("a_stock_history", "a_stock_history_15m"):
            paths = sorted((base / kind).glob("*/" + code + "_kline.json"))
            if not paths:
                raise FileNotFoundError("No sample files: {} {}".format(kind, code))
            for path in paths:
                raw = path.read_bytes()
                document = json.loads(raw.decode("utf-8-sig"))
                if str(document.get("code", code)).zfill(6) != code:
                    raise ValueError("Stock code mismatch: " + str(path))
                if kind == "a_stock_history_15m" and document.get("volume_unit") != "share":
                    raise ValueError("This audit expects minute volume in shares: " + str(path))
                rows = document["data"]
                item = fingerprint(path, raw)
                item.update(rows=len(rows), metadata={
                    key: value for key, value in document.items() if key not in ("data", "name")
                })
                files.append(item)
                for row in rows:
                    day = iso_day(row["day"])
                    if kind == "a_stock_history":
                        duplicate["daily"] += day in daily
                        daily[day] = row
                        daily_support[day].add(code)
                    else:
                        if day != row["time"][:10]:
                            raise ValueError("Minute date mismatch: " + str(path))
                        slot = row["time"][11:16]
                        duplicate["minute"] += slot in minute[day]
                        minute[day][slot] = row
                        minute_support[day].add(code)
        if not daily or not minute:
            raise ValueError("Empty sample daily/minute data: " + code)
        daily_by[code], minute_by[code] = daily, dict(minute)
        duplicates[code] = dict(duplicate)
    return daily_by, minute_by, daily_support, minute_support, files, duplicates


def raw_tick_checks(base, codes):
    result = []
    for year, month, day, code in RAW_CHECKS:
        if code not in codes:
            continue
        path = base / "a_stock_tick" / year / month / (day + ".zip")
        if not path.is_file():
            result.append({"code": code, "date": day, "zip": str(path), "error": "missing ZIP"})
            continue
        with zipfile.ZipFile(path) as archive:
            members = [name for name in archive.namelist()
                       if Path(name).name == code + ".csv"]
            if len(members) != 1:
                raise ValueError("Expected one stock member: " + str(path))
            raw = archive.read(members[0])
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        timestamps, volumes, outside, invalid = [], [], [], 0
        for row in rows[1:]:
            try:
                stamp = datetime.strptime(row[0].strip(), "%Y-%m-%d %H:%M:%S")
                float(row[1])
                lots = float(row[2])
                timestamps.append(stamp)
                volumes.append(lots)
                tm = stamp.time()
                if tm < time(9, 15) or time(11, 30) < tm < time(13) or tm > time(15):
                    outside.append(row[:3])
            except (ValueError, IndexError):
                invalid += 1
        result.append({
            "code": code, "date": day, "zip": str(path), "member": members[0],
            "member_sha256": hashlib.sha256(raw).hexdigest(),
            "header": rows[0], "rows": len(rows) - 1,
            "first_rows": rows[1:3], "last_rows": rows[-2:],
            "order_reversals": sum(b < a for a, b in zip(timestamps, timestamps[1:])),
            "negative_lots": sum(value < 0 for value in volumes),
            "outside_normal_sessions_count": len(outside), "outside_examples": outside[:3],
            "invalid_rows": invalid, "volume_hands": sum(volumes),
            "distinct_seconds": len(set(timestamps)),
        })
    return result


def audit(base, codes=DEFAULT_CODES, minimum_support=5, check_raw=True):
    daily_by, minute_by, support_d, support_m, files, duplicates = load_sample(base, codes)
    all_dates = sorted(set(support_d) | set(support_m))
    support = {day: len(support_d[day] | support_m[day]) for day in all_dates}
    dates = [day for day in all_dates if support[day] >= minimum_support]
    if not dates:
        raise ValueError("No dates meet the stock support threshold")
    indexes = {day: i for i, day in enumerate(dates)}
    source_counts, source_dates = defaultdict(Counter), defaultdict(set)
    source_errors = defaultdict(lambda: defaultdict(list))
    stocks, close_examples, reference_examples = [], [], []
    missing, incomplete, volume_examples, extreme_examples = [], [], [], []
    reference_years = Counter()
    slot_set = set(SLOTS)
    for code in codes:
        daily, minute = daily_by[code], minute_by[code]
        counts, transitions, references = Counter(), [], []
        last_source = None
        first_minute, last_minute = min(minute), max(minute)
        for day in dates:
            if first_minute <= day <= last_minute and day not in minute:
                missing.append({"code": code, "date": day})
        for day, bars in sorted(minute.items()):
            rows = list(bars.values())
            sources = {row.get("source", "unknown") for row in rows}
            source = next(iter(sources)) if len(sources) == 1 else "mixed"
            if source != last_source:
                transitions.append([day, source])
                last_source = source
            source_dates[source].add(day)
            sc = source_counts[source]
            sc["stock_days"] += 1
            sc["bars"] += len(rows)
            sc["null_amount"] += sum(row.get("amount") is None for row in rows)
            regular = slot_set.issubset(bars)
            counts["minute_days"] += 1
            counts["minute_bars"] += len(rows)
            counts["regular16_complete"] += regular
            counts["auction_days"] += "09:30" in bars
            counts["missing_1500"] += "15:00" not in bars
            counts["mixed_source_days"] += len(sources) > 1
            counts["unexpected_slot_bars"] += sum(slot not in slot_set | {"09:30"} for slot in bars)
            sc["regular16_complete"] += regular
            sc["auction_days"] += "09:30" in bars
            if not regular:
                incomplete.append({"code": code, "date": day,
                                   "missing_slots": sorted(slot_set - set(bars)), "slots": sorted(bars)})
            if day not in daily:
                counts["minute_without_daily"] += 1
                continue
            dr = daily[day]
            counts["overlap_days"] += 1
            sc["overlap_days"] += 1
            volume = sum(float(row["volume"]) for row in rows) / 100
            daily_volume = float(dr["volume"])
            volume_error = (volume - daily_volume) / daily_volume if daily_volume else None
            if volume_error is not None and abs(volume_error) > .01:
                volume_examples.append({"code": code, "date": day, "source": source,
                                        "minute_hands": volume, "daily_hands": daily_volume,
                                        "difference_pct": round(volume_error * 100, 5)})
            if not regular:
                continue
            sc["compared_complete_days"] += 1
            first, last = bars[min(bars)], bars[max(bars)]
            prices = {"open": first["open"], "close": last["close"],
                      "high": max(row["high"] for row in rows),
                      "low": min(row["low"] for row in rows)}
            mismatches = []
            for metric, value in prices.items():
                tolerance = .015 if metric == "close" else .03
                bad = abs(value - dr[metric]) > tolerance + 1e-8
                counts[metric + "_mismatch"] += bad
                sc[metric + "_mismatch"] += bad
                if bad:
                    mismatches.append(metric)
            if "close" in mismatches:
                close_examples.append({"code": code, "date": day, "source": source,
                                       "minute_close": prices["close"], "daily_close": dr["close"],
                                       "delta": round(prices["close"] - dr["close"], 4)})
            if ("high" in mismatches or "low" in mismatches) and len(extreme_examples) < 12:
                extreme_examples.append({"code": code, "date": day,
                                         "minute_high": prices["high"], "daily_high": dr["high"],
                                         "minute_low": prices["low"], "daily_low": dr["low"]})
            if volume_error is not None:
                counts["volume_diff_over_1pct"] += abs(volume_error) > .01
                sc["volume_diff_over_1pct"] += abs(volume_error) > .01
                source_errors[source]["volume"].append(abs(volume_error))
            amounts = [row.get("amount") for row in rows]
            if all(value is not None for value in amounts) and dr.get("amount_wan"):
                daily_amount = float(dr["amount_wan"]) * 10000
                error = (sum(amounts) - daily_amount) / daily_amount
                counts["amount_diff_over_1pct"] += abs(error) > .01
                source_errors[source]["amount"].append(abs(error))
        for day, dr in sorted(daily.items()):
            i = indexes.get(day)
            if i is None or i == 0:
                continue
            previous = dates[i - 1]
            if previous not in daily:
                counts["previous_market_day_missing"] += 1
                continue
            previous_close = float(daily[previous]["close"])
            reference = float(dr["close"]) - float(dr["change"])
            delta = reference - previous_close
            if abs(delta) > .015 + 1e-8:
                counts["reference_mismatch"] += 1
                reference_years[day[:4]] += 1
                example = {"code": code, "date": day, "prev_date": previous,
                           "prev_close": previous_close, "reference": round(reference, 4),
                           "delta": round(delta, 4)}
                references.append(example)
                reference_examples.append(example)
        stocks.append({"code": code, "daily_days": len(daily),
                       "daily_min": min(daily), "daily_max": max(daily),
                       "minute_min": min(minute), "minute_max": max(minute),
                       "counts": dict(counts), "transitions": transitions,
                       "reference_examples": references[:10]})
    periods = {}
    for year in sorted({day[:4] for day in dates}):
        selected = [day for day in dates if day.startswith(year)]
        periods[year] = {
            "days": len(selected), "first": min(selected), "last": max(selected),
            "minimum_support": min(support[day] for day in selected),
            "daily_supported_days": sum(len(support_d[day]) >= minimum_support for day in selected),
            "minute_supported_days": sum(len(support_m[day]) >= minimum_support for day in selected),
            "weekend_dates": [day for day in selected if date.fromisoformat(day).weekday() >= 5],
        }
    source_metrics = {}
    for source, counts in source_counts.items():
        metrics = {"counts": dict(counts), "first": min(source_dates[source]),
                   "last": max(source_dates[source]), "distinct_days": len(source_dates[source])}
        for measure in ("volume", "amount"):
            errors = source_errors[source][measure]
            metrics[measure + "_abs_relative_median"] = percentile(errors, .5)
            metrics[measure + "_abs_relative_p95"] = percentile(errors, .95)
        source_metrics[source] = metrics
    evidence = {
        "source_base": str(base),
        "calendar_rule": "Union daily and minute evidence per stock; count each stock once; "
                         "retain dates supported by >={} of {} stocks. Use actual row dates.".format(
                             minimum_support, len(codes)),
        "periods": periods, "weak_dates": [day for day in all_dates if support[day] < minimum_support],
        "large_gaps": [{"from": a, "to": b,
                        "calendar_day_gap": (date.fromisoformat(b) - date.fromisoformat(a)).days}
                       for a, b in zip(dates, dates[1:])
                       if (date.fromisoformat(b) - date.fromisoformat(a)).days >= 6],
        "per_stock": stocks, "source_metrics": source_metrics,
        "close_mismatch_examples": close_examples,
        "reference_mismatch_examples": reference_examples,
        "files": files, "duplicate_counts": duplicates,
        "missing_minute_stock_days": missing, "incomplete_minute_stock_days": incomplete,
        "volume_difference_over_1pct_examples": volume_examples,
        "extreme_mismatch_examples": extreme_examples,
        "reference_mismatch_by_year": dict(reference_years),
        "source_scripts": [fingerprint(base / name) for name in
                           ("build_kline_15m_from_ticks.py", "fetch_kline_15m_sina.py")
                           if (base / name).is_file()],
        "comparison_note": "Compare complete regular-16 days with daily records. Include auction in "
                           "daily OHLC/volume. Close tolerance 0.015; OHL 0.03; epsilon 1e-8. "
                           "Error percentiles use lower order statistics; relative errors are fractions.",
        "raw_tick_spot_checks": raw_tick_checks(base, codes) if check_raw else [],
    }
    document = {
        "schema_version": 1, "calendar_type": "derived_local_sample_not_official",
        "created_utc": datetime.now(timezone.utc).isoformat(), "sample_codes": list(codes),
        "minimum_unique_stock_support": minimum_support,
        "dates": dates, "support": support,
        "daily_support": {day: len(support_d[day]) for day in all_dates},
        "minute_support": {day: len(support_m[day]) for day in all_dates}, "evidence": evidence,
    }
    return document, minute_by


def cross_check_engine(base, document, minute_by):
    """Independently check selected source baselines/classifications/return arithmetic."""
    sys.path.insert(0, str(ROOT))
    from app.analysis01.engine import analyze_stock

    code = "002624" if "002624" in minute_by else document["sample_codes"][0]
    minutes, calendar = minute_by[code], document["dates"]
    indexes = {day: i for i, day in enumerate(calendar)}
    history_dirs = sorted(path for path in (base / "a_stock_history").iterdir() if path.is_dir())
    minute_dirs = sorted(path for path in (base / "a_stock_history_15m").iterdir() if path.is_dir())
    result = analyze_stock(code, history_dirs, minute_dirs, calendar, thresholds=(1.5, 2., 3.))
    checked, returns = 0, 0
    for row in result["rows"]:
        day, index = row["date"], indexes[row["date"]]
        bars = minutes[day]
        previous = calendar[index - 20:index]
        assert len(previous) == 20
        medians = [statistics.median(minutes[p][slot]["volume"] / 100 for p in previous)
                   for slot in SLOTS]
        ratios = [bars[slot]["volume"] / 100 / median for slot, median in zip(SLOTS, medians)]
        triggered = [i for i, ratio in enumerate(ratios) if ratio >= row["threshold"]]
        first = triggered[0] if triggered else None
        if first is None:
            pattern = "none"
        elif first < 2:
            pattern = ("early_only" if not any(i >= 2 for i in triggered) else
                       "early_late" if any(i >= 14 for i in triggered) else "early_other")
        elif 6 <= first <= 11:
            pattern = "midday_first"
        else:
            pattern = "late_first" if first >= 14 else "other_first"
        assert row["pattern"] == pattern, (day, row["threshold"], pattern)
        assert all(minutes[p][slot]["source"] == row["source"]
                   for p in previous + [day] for slot in SLOTS)
        if first is not None:
            assert abs(row["first_baseline"] - medians[first]) < 1e-7
        for horizon in (1, 2, 3, 5, 10):
            if row["return_" + str(horizon)] is None:
                continue
            target = calendar[index + horizon]
            expected = (minutes[target]["15:00"]["close"] / bars["15:00"]["close"] - 1) * 100
            assert row["target_" + str(horizon)] == target
            assert abs(row["return_" + str(horizon)] - expected) < 1e-10
            assert all(minutes[p][slot]["source"] == row["source"]
                       for p in calendar[index:index + horizon + 1] for slot in SLOTS)
            returns += 1
        checked += 1
    return {"stock": code, "checked_threshold_rows": checked,
            "checked_nonmissing_returns": returns,
            "eligible_unique_days": result["diagnostics"]["eligible_days"],
            "classification_baseline_and_return_crosscheck": "pass"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=DEFAULT_BASE)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/analysis01/calendar.json")
    parser.add_argument("--codes", nargs="+", default=list(DEFAULT_CODES))
    parser.add_argument("--minimum-support", type=int, default=5)
    parser.add_argument("--skip-raw-ticks", action="store_true")
    parser.add_argument("--cross-check-engine", action="store_true")
    args = parser.parse_args()
    codes = list(dict.fromkeys(args.codes))
    if any(not re.fullmatch(r"[0-9]{6}", code) for code in codes):
        parser.error("sample codes must contain six digits")
    if not 1 <= args.minimum_support <= len(codes):
        parser.error("minimum-support must be between 1 and the number of sample stocks")
    base, output = args.base.resolve(), args.output.resolve()
    if base == output or base in output.parents:
        parser.error("output must be outside the read-only source data tree")
    document, minutes = audit(base, codes, args.minimum_support, not args.skip_raw_ticks)
    if args.cross_check_engine:
        if not __debug__:
            parser.error("engine cross-check requires normal Python mode (do not use -O)")
        document["evidence"]["engine_cross_check"] = cross_check_engine(base, document, minutes)
    document["evidence"]["audit_script"] = fingerprint(Path(__file__))
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(output)
    print(json.dumps({"output": str(output), "stocks": len(codes),
                      "calendar_days": len(document["dates"]), "first": document["dates"][0],
                      "last": document["dates"][-1], "source_files": len(document["evidence"]["files"]),
                      "engine_cross_check": document["evidence"].get("engine_cross_check")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
