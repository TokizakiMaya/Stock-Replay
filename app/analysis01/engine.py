"""Evaluate volume-event stock-days without skipping missing market days.

This deliberately does not use the chart repository's per-value Decimal path.
Prices remain in yuan and all reported returns are percentages. Only eligible
stock-days are returned; exclusions are counted in ``diagnostics``. No input
file is written. See docs/analysis-01-execution-contract.md for frozen rules.
"""

import json
import math
import re
from collections import Counter
from datetime import date
from pathlib import Path

import numpy as np


SLOTS = (
    "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
    "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00",
)
HORIZONS = (1, 2, 3, 5, 10)
OUTPUT_FIELDS = (
    "code name date source threshold eligible pattern mask first_time first_ratio "
    "first_direction early_ratio later_ratio_mean later_ratio_max late_ratio_mean "
    "decay price_state event_to_close hold_fraction break_event_low day_return "
    "prior5 prior20 position20 early_volume_share late_volume_share trigger_count "
    "trigger_segments repeat5 streak return_1 return_2 return_3 return_5 return_10 "
    "high_1 low_1 high_5 low_5 high_10 low_10 next_open_return quality partition "
    "close_below_event_low first_volume first_baseline event_close event_low "
    "event_high close day_volume target_1 target_2 target_3 target_5 target_10 "
    "reason_1 reason_2 reason_3 reason_5 reason_10"
).split()
_SLOT_INDEX = {slot: index for index, slot in enumerate(SLOTS)}


def _number(value):
    if value is None or isinstance(value, bool):
        raise ValueError("missing/boolean number")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("nonfinite number")
    return value


def _ohlc(row):
    values = [_number(row[key]) for key in ("open", "high", "low", "close")]
    op, hi, lo, cl = values
    if min(values) <= 0 or hi < max(op, lo, cl) or lo > min(op, cl):
        raise ValueError("invalid OHLC")
    return values


def _iso(value):
    value = str(value)
    if len(value) == 8 and value.isdigit():
        value = value[:4] + "-" + value[4:6] + "-" + value[6:]
    if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
        raise ValueError("invalid date")
    return value


def _read(path, code, diagnostics):
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(document, dict) or not isinstance(document.get("data"), list):
            raise ValueError("expected JSON object with data list")
        if str(document.get("code", code)).zfill(6) != code:
            raise ValueError("stock code does not match filename")
        return document
    except (OSError, UnicodeError, ValueError) as exc:
        diagnostics["file_errors"].append({"path": str(path), "error": str(exc)})
        return None


def _pattern(triggered):
    indexes = np.flatnonzero(triggered)
    if not len(indexes):
        return "none", None
    first = int(indexes[0])
    if first < 2:
        if not np.any(triggered[2:]):
            return "early_only", first
        return ("early_late" if np.any(triggered[14:]) else "early_other"), first
    if 6 <= first <= 11:
        return "midday_first", first
    return ("late_first" if first >= 14 else "other_first"), first


def analyze_stock(code, history_dirs, minute_dirs, calendar, thresholds=(2.0,), baseline=20):
    """Return per-threshold eligible observations plus exhaustive exclusions.

    ``calendar`` is a complete, sorted market-date calendar, not this stock's
    observed dates. Missing stock-days never shift a horizon or baseline.
    """
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("code must contain six digits")
    calendar = list(calendar)
    if calendar != sorted(set(calendar)) or any(_iso(day) != day for day in calendar):
        raise ValueError("calendar must be ascending unique ISO dates")
    if isinstance(baseline, bool) or not isinstance(baseline, int) or baseline < 1:
        raise ValueError("baseline must be a positive integer")
    thresholds = tuple(_number(value) for value in thresholds)
    if not thresholds or len(set(thresholds)) != len(thresholds) or min(thresholds) <= 0:
        raise ValueError("thresholds must be unique positive finite numbers")
    n = len(calendar)
    indexes = {day: index for index, day in enumerate(calendar)}
    bars = np.full((n, 16, 5), np.nan)
    sources = np.zeros((n, 16), dtype=np.int16)
    unadjusted = np.zeros((n, 16), dtype=bool)
    seen = np.zeros(n, dtype=bool)
    conflict = np.zeros(n, dtype=bool)
    daily_conflict = np.zeros(n, dtype=bool)
    auction = np.full((n, 4), np.nan)
    auction_source = np.zeros(n, dtype=np.int16)
    auction_unadjusted = np.zeros(n, dtype=bool)
    daily = np.full((n, 5), np.nan)
    source_ids = {"unknown": 0}
    source_names = ["unknown"]
    counts = Counter()
    diagnostics = {"code": code, "calendar_days": n, "file_errors": []}
    name = code

    for directory in minute_dirs:
        path = Path(directory) / (code + "_kline.json")
        document = _read(path, code, diagnostics)
        if document is None:
            continue
        counts["minute_files"] += 1
        name = str(document.get("name") or name)
        if document.get("period") != "15m" or document.get("volume_unit") not in ("share", "hand"):
            diagnostics["file_errors"].append({"path": str(path), "error": "unknown period/volume unit"})
            continue
        multiplier = .01 if document["volume_unit"] == "share" else 1.0
        for raw in document["data"]:
            counts["raw_minute_bars"] += 1
            di = None
            try:
                if not isinstance(raw, dict):
                    raise ValueError("invalid bar object")
                timestamp = raw["time"]
                if not isinstance(timestamp, str) or len(timestamp) != 19 or timestamp[10] != " " or timestamp[16:] != ":00":
                    raise ValueError("invalid timestamp")
                day, slot = timestamp[:10], timestamp[11:16]
                di = indexes.get(day)
                if di is None:
                    counts["outside_calendar_bars"] += 1
                    continue
                seen[di] = True
                if "day" in raw and _iso(raw["day"]) != day:
                    raise ValueError("day does not match timestamp")
                values = _ohlc(raw)
                volume = _number(raw["volume"]) * multiplier
                if volume < 0:
                    raise ValueError("negative volume")
                source = str(raw.get("source") or document.get("source") or "unknown")
                if source not in source_ids:
                    source_ids[source] = len(source_names)
                    source_names.append(source)
                sid = source_ids[source]
                is_unadjusted = raw.get("adjust", document.get("adjust")) == "none"
                if slot == "09:30":
                    counts["auction_bars"] += 1
                    if np.isfinite(auction[di]).all() and (not np.array_equal(auction[di], values) or auction_source[di] != sid or auction_unadjusted[di] != is_unadjusted):
                        conflict[di] = True
                        counts["conflicting_auction_bars"] += 1
                    auction[di] = values
                    auction_source[di] = sid
                    auction_unadjusted[di] = is_unadjusted
                    continue
                si = _SLOT_INDEX.get(slot)
                if si is None:
                    counts["nonregular_bars"] += 1
                    continue
                values.append(volume)
                if np.isfinite(bars[di, si]).all():
                    if np.array_equal(bars[di, si], values) and sources[di, si] == sid and unadjusted[di, si] == is_unadjusted:
                        counts["duplicate_bars"] += 1
                    else:
                        counts["conflicting_bars"] += 1
                        conflict[di] = True
                bars[di, si] = values
                sources[di, si] = sid
                unadjusted[di, si] = is_unadjusted
            except (KeyError, TypeError, ValueError, OverflowError):
                counts["invalid_minute_bars"] += 1
                # Invalid duplicates cannot silently disappear behind a valid row.
                if di is not None:
                    conflict[di] = True

    for directory in history_dirs:
        path = Path(directory) / (code + "_kline.json")
        document = _read(path, code, diagnostics)
        if document is None:
            continue
        counts["daily_files"] += 1
        name = str(document.get("name") or name)
        for raw in document["data"]:
            try:
                if not isinstance(raw, dict):
                    raise ValueError("invalid daily object")
                di = indexes.get(_iso(raw["day"]))
                if di is None:
                    continue
                values = _ohlc(raw)
                try:
                    change = _number(raw.get("change"))
                except (ValueError, TypeError, OverflowError):
                    change = np.nan
                values.append(change)
                if np.isfinite(daily[di, :4]).all() and not np.array_equal(daily[di], values, equal_nan=True):
                    daily_conflict[di] = True
                    counts["conflicting_daily_bars"] += 1
                daily[di] = values
            except (KeyError, TypeError, ValueError, OverflowError):
                counts["invalid_daily_bars"] += 1

    finite = np.isfinite(bars).all(axis=(1, 2))
    same_source = (sources == sources[:, :1]).all(axis=1) & (sources[:, 0] != 0)
    complete = finite & same_source & unadjusted.all(axis=1) & ~conflict
    day_source = sources[:, 0]
    volume = bars[:, :, 4]
    close = bars[:, 15, 3]
    op = bars[:, 0, 0].copy()
    hi = bars[:, :, 1].max(axis=1)
    lo = bars[:, :, 2].min(axis=1)
    has_auction = np.isfinite(auction).all(axis=1)
    op[has_auction] = auction[has_auction, 0]
    hi[has_auction] = np.maximum(hi[has_auction], auction[has_auction, 1])
    lo[has_auction] = np.minimum(lo[has_auction], auction[has_auction, 2])

    quality = np.full(n, "incomplete_minutes", dtype=object)
    for di in np.flatnonzero(complete):
        if has_auction[di] and (auction_source[di] != day_source[di] or not auction_unadjusted[di]):
            quality[di] = "auction_basis_mismatch"
        elif daily_conflict[di] or (di > 0 and daily_conflict[di - 1]):
            quality[di] = "daily_conflict"
        elif not np.isfinite(daily[di, :4]).all():
            quality[di] = "missing_daily"
        elif abs(close[di] - daily[di, 3]) > .015:
            quality[di] = "close_mismatch"
        elif max(abs(op[di] - daily[di, 0]), abs(hi[di] - daily[di, 1]), abs(lo[di] - daily[di, 2])) > .030000001:
            quality[di] = "ohl_mismatch"
        elif di == 0 or not np.isfinite(daily[di - 1, 3]) or not np.isfinite(daily[di, 4]):
            quality[di] = "reference_unavailable"
        elif abs(daily[di, 3] - daily[di, 4] - daily[di - 1, 3]) > .015:
            quality[di] = "reference_mismatch"
        else:
            quality[di] = "verified"
    verified = quality == "verified"

    runs = np.zeros(n, dtype=np.int32)
    for di in range(n):
        if complete[di]:
            runs[di] = runs[di - 1] + 1 if di and day_source[di] == day_source[di - 1] else 1
    medians = np.full((n, 16), np.nan)
    if n > baseline:
        windows = np.lib.stride_tricks.sliding_window_view(volume, baseline, axis=0)
        medians[baseline:] = np.median(windows[:-1], axis=-1)
    positive_baseline = np.isfinite(medians).all(axis=1) & (medians > 0).all(axis=1)
    eligible = (runs > baseline) & positive_baseline
    exclusions = Counter()
    for di in np.flatnonzero(seen & ~eligible):
        if conflict[di]:
            exclusions["conflict_or_invalid"] += 1
        elif not finite[di]:
            exclusions["incomplete_regular_slots"] += 1
        elif not same_source[di]:
            exclusions["mixed_or_unknown_source"] += 1
        elif not unadjusted[di].all():
            exclusions["adjusted_minutes"] += 1
        elif runs[di] <= baseline:
            exclusions["insufficient_consecutive_same_source_history"] += 1
        else:
            exclusions["zero_or_invalid_volume_baseline"] += 1

    observations = []
    pattern_counts = Counter()
    reason_counts = {str(h): Counter() for h in HORIZONS}
    base_rows = []
    for di in np.flatnonzero(eligible):
        day = calendar[di]
        total = float(volume[di].sum())
        context = {"prior5": None, "prior20": None, "position20": None}
        for period in (5, 20):
            start = di - period - 1
            if start >= 0 and verified[start:di].all() and (day_source[start:di] == day_source[di]).all():
                context["prior" + str(period)] = float((close[di - 1] / close[start] - 1) * 100)
        start = di - 20
        if start >= 0 and verified[start:di].all() and (day_source[start:di] == day_source[di]).all():
            upper, lower = hi[start:di].max(), lo[start:di].min()
            if upper > lower:
                context["position20"] = float((close[di - 1] - lower) / (upper - lower))
        row = {
            "code": code, "name": name, "date": day, "source": source_names[day_source[di]],
            "eligible": True, "quality": quality[di],
            "partition": "discovery" if day < "2025-01-01" else "validation" if day < "2026-01-01" else "followup",
            "close": float(close[di]), "day_volume": total,
            "day_return": float((close[di] / op[di] - 1) * 100),
            "early_volume_share": float(volume[di, :2].sum() / total) if total else None,
            "late_volume_share": float(volume[di, 14:].sum() / total) if total else None,
            "next_open_return": None, **context,
        }
        for h in HORIZONS:
            end = di + h
            row["target_" + str(h)] = calendar[end] if end < n else None
            row["return_" + str(h)] = None
            if h in (1, 5, 10):
                row["high_" + str(h)] = row["low_" + str(h)] = None
            if not verified[di]:
                reason = "current_" + quality[di]
            elif end >= n:
                reason = "end_of_calendar"
            elif not complete[di + 1:end + 1].all():
                reason = "future_missing_or_incomplete"
            elif not (day_source[di + 1:end + 1] == day_source[di]).all():
                reason = "future_source_change"
            elif not verified[di + 1:end + 1].all():
                bad = int(np.flatnonzero(~verified[di + 1:end + 1])[0]) + di + 1
                reason = "future_" + quality[bad]
            else:
                reason = "ok"
                row["return_" + str(h)] = float((close[end] / close[di] - 1) * 100)
                if h in (1, 5, 10):
                    row["high_" + str(h)] = float((hi[di + 1:end + 1].max() / close[di] - 1) * 100)
                    row["low_" + str(h)] = float((lo[di + 1:end + 1].min() / close[di] - 1) * 100)
                if h == 1:
                    row["next_open_return"] = float((op[end] / close[di] - 1) * 100)
            row["reason_" + str(h)] = reason
            reason_counts[str(h)][reason] += 1
        base_rows.append((int(di), row))

    for threshold in thresholds:
        recent = {}
        last_index, last_pattern, streak = -2, None, 0
        for di, base_row in base_rows:
            ratios = volume[di] / medians[di]
            triggered = ratios >= threshold
            pattern, first = _pattern(triggered)
            streak = streak + 1 if di == last_index + 1 and pattern == last_pattern else 1
            repeat = sum(recent.get(previous) == pattern for previous in range(max(0, di - 5), di))
            recent[di] = pattern
            last_index, last_pattern = di, pattern
            early = float(ratios[:2].max())
            later = float(ratios[2:].mean())
            row = {**base_row, "threshold": threshold, "pattern": pattern,
                   "mask": "".join("1" if triggered[a:b].any() else "0" for a, b in ((0, 2), (2, 6), (6, 12), (12, 14), (14, 16))),
                   "early_ratio": early, "later_ratio_mean": later, "later_ratio_max": float(ratios[2:].max()),
                   "late_ratio_mean": float(ratios[14:].mean()), "decay": later <= early * .5,
                   "trigger_count": int(triggered.sum()),
                   "trigger_segments": int(triggered[0]) + int(np.count_nonzero(triggered[1:] & ~triggered[:-1])),
                   "repeat5": repeat, "streak": streak,
                   "first_time": None, "first_ratio": None, "first_direction": "none",
                   "first_volume": None, "first_baseline": None,
                   "event_close": None, "event_low": None, "event_high": None,
                   "price_state": "none", "event_to_close": None, "hold_fraction": None,
                   "break_event_low": None, "close_below_event_low": None}
            if first is not None:
                event = bars[di, first]
                start = 2 if first < 2 else first + 1
                row.update({"first_time": SLOTS[first], "first_ratio": float(ratios[first]),
                            "first_direction": "up" if event[3] > event[0] else "down" if event[3] < event[0] else "flat",
                            "first_volume": float(event[4]), "first_baseline": float(medians[di, first]),
                            "event_close": float(event[3]), "event_low": float(event[2]), "event_high": float(event[1])})
                if start < 16:
                    broken = bool((bars[di, start:, 2] < event[2]).any())
                    row.update({"price_state": "broken" if broken else "held" if close[di] >= event[3] else "faded",
                                "event_to_close": float((close[di] / event[3] - 1) * 100),
                                "hold_fraction": float((bars[di, start:, 3] >= event[3]).mean()),
                                "break_event_low": broken, "close_below_event_low": bool(close[di] < event[2])})
                else:
                    row["price_state"] = "unobservable"
            observations.append(row)
            pattern_counts[str(threshold) + ":" + pattern] += 1
    diagnostics.update(dict(counts))
    diagnostics.update({"observed_days": int(seen.sum()), "complete_days": int(complete.sum()),
                        "eligible_days": int(eligible.sum()), "excluded_days": int((seen & ~eligible).sum()),
                        "unobserved_calendar_days": int((~seen).sum()), "output_rows": len(observations),
                        "exclusions": dict(exclusions), "patterns": dict(pattern_counts),
                        "quality_complete_days": dict(Counter(quality[complete])),
                        "quality_eligible_days": dict(Counter(quality[eligible])),
                        "source_complete_days": dict(Counter(source_names[sid] for sid in day_source[complete])),
                        "outcome_reasons": {h: dict(counts) for h, counts in reason_counts.items()}})
    return {"rows": observations, "diagnostics": diagnostics, "name": name}
