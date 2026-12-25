"""Summarize the pre-registered volume-timing study from numeric SQLite rows.

Returns and differences are percentage points. This script never treats a missing
future label as zero and never matches on an outcome. Run after run_analysis01.
"""

import argparse
import csv
import json
import math
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd


HORIZONS = (1, 2, 3, 5, 10)
PATTERNS = {"early_only": 1, "early_late": 2, "early_other": 3,
            "midday_first": 4, "late_first": 5, "other_first": 6, "none": 7}
STATES = {"held": 1, "faded": 2, "broken": 3}
DIRECTIONS = {"up": 1, "down": 2, "flat": 3, "none": 0}
INTRADAY_METRICS = {
    "event_to_close": "首放量棒收盘至当天收盘收益",
    "day_return": "当日开盘至收盘收益（存在竞价棒时采用其开盘）",
    "next_open_return": "下一市场交易日开盘相对当天收盘收益",
}
LABELS = {
    "all": "全部可判定股票日", "early_only": "早盘放量，此后未再触发",
    "early_late": "早盘与尾盘均放量", "early_other": "早盘及其他后续时段放量，尾盘未触发",
    "midday_first": "午间首次放量", "late_first": "尾盘首次放量",
    "other_first": "其他时段首次放量", "none": "全天未触发",
    "early_only_held": "早盘孤立放量：未破事件低点且收盘不低于事件价",
    "early_only_faded": "早盘孤立放量：未破事件低点但收盘低于事件价",
    "early_only_broken": "早盘孤立放量：10:00后曾跌破事件低点",
}
CONTRASTS = (
    ("early_only_held", "early_only_faded"),
    ("early_only_held", "early_only_broken"),
    ("early_only_held", "late_first"),
    ("early_only", "late_first"),
    ("midday_first", "late_first"),
    ("early_only_held_decay", "early_only_broken_decay"),
)


def clean_json(value):
    if isinstance(value, dict):
        return {str(k): clean_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def sql_category(column, mapping):
    clauses = " ".join("WHEN '{}' THEN {}".format(str(k).replace("'", "''"), int(v))
                       for k, v in mapping.items())
    return "CASE {} {} ELSE 0 END AS {}".format(column, clauses, column)


def load_frame(connection, threshold, source_mapping, chunksize=150000):
    """SQL encodes repeated strings before transfer; only required columns load."""
    fields = ["CAST(code AS INTEGER) AS code", "CAST(replace(date,'-','') AS INTEGER) AS day",
              sql_category("source", source_mapping), sql_category("pattern", PATTERNS),
              sql_category("price_state", STATES), sql_category("first_direction", DIRECTIONS),
              "decay", "prior20", "first_ratio", "repeat5", "streak", "event_to_close",
              "day_return", "next_open_return"]
    for h in HORIZONS:
        fields += ["return_{}".format(h), "CAST(replace(target_{},'-','') AS INTEGER) AS target_{}".format(h, h)]
    chunks = []
    query = "SELECT {} FROM observations WHERE eligible=1 AND threshold=? ORDER BY date,code".format(",".join(fields))
    for chunk in pd.read_sql_query(query, connection, params=(float(threshold),), chunksize=chunksize):
        for name in ("code", "day"):
            chunk[name] = chunk[name].astype("int32")
        for name in ("source", "pattern", "price_state", "first_direction", "decay"):
            chunk[name] = chunk[name].fillna(-1 if name == "decay" else 0).astype("int16")
        for h in HORIZONS:
            chunk["target_{}".format(h)] = chunk["target_{}".format(h)].fillna(0).astype("int32")
        for name in ("repeat5", "streak"):
            chunk[name] = chunk[name].fillna(0).astype("int16")
        # Leave prices/returns as float64 to retain source numerical precision.
        chunks.append(chunk)
    return pd.concat(chunks, ignore_index=True) if chunks else pd.DataFrame(columns=["code", "day"])


def group_masks(frame, detailed=True):
    n = len(frame)
    groups = {"all": np.ones(n, dtype=bool)}
    patterns, states = frame["pattern"].to_numpy(), frame["price_state"].to_numpy()
    for name, code in PATTERNS.items():
        groups[name] = patterns == code
    early = groups["early_only"]
    decay = frame["decay"].to_numpy()
    for name, code in STATES.items():
        mask = early & (states == code)
        groups["early_only_" + name] = mask
        groups["early_only_" + name + "_decay"] = mask & (decay == 1)
        groups["early_only_" + name + "_no_decay"] = mask & (decay == 0)
    if detailed:
        direction = frame["first_direction"].to_numpy()
        for name in ("early_only", "midday_first", "late_first", "early_late"):
            for label in ("up", "down", "flat"):
                groups[name + "_" + label] = groups[name] & (direction == DIRECTIONS[label])
        ratio = frame["first_ratio"].to_numpy(dtype=float)
        trend = frame["prior20"].to_numpy(dtype=float)
        for name in ("early_only", "midday_first", "late_first"):
            for label, condition in (("ratio2_3", (ratio >= 2) & (ratio < 3)),
                                     ("ratio3_5", (ratio >= 3) & (ratio < 5)),
                                     ("ratio5plus", ratio >= 5),
                                     ("prior20_down", trend < -5),
                                     ("prior20_flat", (trend >= -5) & (trend <= 5)),
                                     ("prior20_up", trend > 5),
                                     ("first_recent", frame["repeat5"].to_numpy() == 0),
                                     ("repeat_recent", frame["repeat5"].to_numpy() > 0)):
                groups[name + "_" + label] = groups[name] & condition
    return groups


def scope_specs(frame):
    """Whole-sample descriptives and pre-fixed time holdouts, with label purging."""
    if frame.empty:
        return []
    return [
        ("overall", int(frame.day.min()), int(frame.day.max()), None),
        ("discovery", 20230101, 20241231, 20241231),
        ("validation", 20250101, 20251231, 20251231),
        ("followup", 20260101, 20261231, 20261231),
        ("year2023", 20230101, 20231231, 20231231),
        ("year2024", 20240101, 20241231, 20241231),
    ]


def valid_outcome(frame, horizon, end=None):
    values = frame["return_{}".format(horizon)].to_numpy(dtype=float)
    target = frame["target_{}".format(horizon)].to_numpy(dtype=np.int64)
    valid = np.isfinite(values) & (target > frame.day.to_numpy())
    if end is not None:
        valid &= target <= end
    return valid


def distribution(values):
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    if not len(values):
        return {"n": 0, "mean": None, "median": None, "positive_pct": None,
                "negative_pct": None, "zero_pct": None, "q10": None, "q25": None,
                "q75": None, "q90": None}
    q = np.quantile(values, [.1, .25, .5, .75, .9])
    return {"n": int(len(values)), "mean": float(np.mean(values)), "median": float(q[2]),
            "positive_pct": float(np.mean(values > 0) * 100),
            "negative_pct": float(np.mean(values < 0) * 100),
            "zero_pct": float(np.mean(values == 0) * 100),
            "q10": float(q[0]), "q25": float(q[1]), "q75": float(q[3]), "q90": float(q[4])}


def block_bootstrap(values, block_length=20, repetitions=500, seed=20261224):
    """Circular moving blocks over the full calendar, retaining unavailable days."""
    values = np.asarray(values, dtype=float)
    valid = np.isfinite(values)
    if not valid.any():
        return {"estimate": None, "ci_low": None, "ci_high": None, "days": 0, "blocks": 0}
    point = float(values[valid].mean())
    n = len(values)
    if valid.sum() < 20 or n < block_length:
        return {"estimate": point, "ci_low": None, "ci_high": None,
                "days": int(valid.sum()), "blocks": n // block_length}
    rng = np.random.default_rng(seed)
    blocks = int(math.ceil(n / block_length))
    starts = rng.integers(0, n, size=(repetitions, blocks))
    indices = (starts[:, :, None] + np.arange(block_length)[None, None, :]) % n
    sample = values[indices.reshape(repetitions, -1)[:, :n]]
    counts = np.isfinite(sample).sum(axis=1)
    means = np.divide(np.nansum(sample, axis=1), counts,
                      out=np.full(repetitions, np.nan), where=counts > 0)
    finite = means[np.isfinite(means)]
    bounds = np.quantile(finite, [.025, .975]) if len(finite) else [np.nan, np.nan]
    return {"estimate": point, "ci_low": float(bounds[0]), "ci_high": float(bounds[1]),
            "days": int(valid.sum()), "blocks": n // block_length}


def daily_contrast(frame, mask_a, mask_b, horizon, valid, calendar, repetitions=500):
    values = frame["return_{}".format(horizon)].to_numpy(dtype=float)
    days = frame.day.to_numpy()
    select_a, select_b = mask_a & valid, mask_b & valid
    a = pd.DataFrame({"day": days[select_a], "value": values[select_a]}).groupby("day")["value"].mean()
    b = pd.DataFrame({"day": days[select_b], "value": values[select_b]}).groupby("day")["value"].mean()
    paired = pd.concat([a.rename("a"), b.rename("b")], axis=1).dropna()
    full = (paired.a - paired.b).reindex(calendar).to_numpy(dtype=float)
    boot = block_bootstrap(full, repetitions=repetitions)
    return {"n_a": int(select_a.sum()), "n_b": int(select_b.sum()),
            "stocks_a": int(frame.loc[select_a, "code"].nunique()),
            "stocks_b": int(frame.loc[select_b, "code"].nunique()),
            "days_a": int(len(a)), "days_b": int(len(b)), "paired_days": int(len(paired)),
            "mean_a_event_weighted": float(values[select_a].mean()) if select_a.any() else None,
            "mean_b_event_weighted": float(values[select_b].mean()) if select_b.any() else None,
            "mean_a_paired_days": float(paired.a.mean()) if len(paired) else None,
            "mean_b_paired_days": float(paired.b.mean()) if len(paired) else None,
            "difference_pp": boot["estimate"], "ci_low_pp": boot["ci_low"], "ci_high_pp": boot["ci_high"],
            "calendar_days": len(calendar), "approx_calendar_blocks": boot["blocks"],
            "ci_status": "short_series" if boot["days"] < 100 else "descriptive_block_interval"}


def matched_contrast(frame, mask_a, mask_b, horizon, valid):
    """Common-cell standardization with fixed A event-count target weights.

    Membership/overlap is selected before inspecting returns. Missing outcomes
    reduce coverage; no stratum or observation is chosen for its return value.
    """
    selected = mask_a | mask_b
    base_a, base_b = int(mask_a.sum()), int(mask_b.sum())
    ratio = frame.first_ratio.to_numpy(dtype=float)
    prior = frame.prior20.to_numpy(dtype=float)
    usable_features = np.isfinite(ratio) & np.isfinite(prior) & (frame.first_direction.to_numpy() > 0)
    selected &= usable_features
    columns = ["code", "source", "day", "first_direction", "prior20", "first_ratio", "return_{}".format(horizon)]
    temp = frame.loc[selected, columns].copy()
    if temp.empty:
        return {"eligible_a": base_a, "eligible_b": base_b, "overlap_a": 0, "overlap_b": 0,
                "overlap_strata": 0, "valid_a": 0, "valid_b": 0,
                "mean_a": None, "mean_b": None, "difference_pp": None, "coverage_a_pct": 0.0,
                "coverage_b_pct": 0.0, "a_weight_with_both_outcomes_pct": 0.0}
    temp["group"] = np.where(mask_a[selected], 0, 1)
    temp["quarter"] = (temp.day // 10000) * 4 + ((temp.day // 100 % 100) - 1) // 3
    temp["trend"] = np.where(temp.prior20 < -5, 0, np.where(temp.prior20 <= 5, 1, 2))
    temp["strength"] = np.where(temp.first_ratio < 3, 0, np.where(temp.first_ratio < 5, 1, 2))
    keys = ["code", "source", "quarter", "trend", "strength", "first_direction"]
    temp["outcome"] = temp["return_{}".format(horizon)].where(valid[selected], np.nan)
    grouped = temp.groupby(keys + ["group"], observed=True).agg(
        n=("day", "size"), valid_n=("outcome", "count"), mean=("outcome", "mean"))
    a = grouped.xs(0, level="group") if 0 in grouped.index.get_level_values("group") else grouped.iloc[:0].droplevel("group")
    b = grouped.xs(1, level="group") if 1 in grouped.index.get_level_values("group") else grouped.iloc[:0].droplevel("group")
    overlap = a.join(b, how="inner", lsuffix="_a", rsuffix="_b")
    observed = overlap.dropna(subset=["mean_a", "mean_b"])
    weights = observed.n_a.to_numpy(dtype=float)
    total_weights = weights.sum()
    return {"eligible_a": base_a, "eligible_b": base_b,
            "features_a": int((mask_a & usable_features).sum()), "features_b": int((mask_b & usable_features).sum()),
            "overlap_a": int(overlap.n_a.sum()), "overlap_b": int(overlap.n_b.sum()),
            "overlap_strata": int(len(overlap)), "strata_with_both_outcomes": int(len(observed)),
            "valid_a": int(observed.valid_n_a.sum()), "valid_b": int(observed.valid_n_b.sum()),
            "mean_a": float(np.average(observed.mean_a, weights=weights)) if total_weights else None,
            "mean_b": float(np.average(observed.mean_b, weights=weights)) if total_weights else None,
            "difference_pp": float(np.average(observed.mean_a - observed.mean_b, weights=weights)) if total_weights else None,
            "coverage_a_pct": float(overlap.n_a.sum() / base_a * 100) if base_a else 0.0,
            "coverage_b_pct": float(overlap.n_b.sum() / base_b * 100) if base_b else 0.0,
            "a_weight_with_both_outcomes_pct": float(total_weights / overlap.n_a.sum() * 100) if overlap.n_a.sum() else 0.0}


def summarize_intraday(frame, groups, scope, source, threshold, end, output):
    """Descriptive within-day outcomes and next open; no equal exposure claim."""
    target = frame.target_1.to_numpy(dtype=np.int64)
    next_date_valid = target > frame.day.to_numpy()
    if end is not None:
        next_date_valid &= target <= end
    for group, mask in groups.items():
        size = int(mask.sum())
        if not size:
            continue
        for metric, label in INTRADAY_METRICS.items():
            values = frame[metric].to_numpy(dtype=float)
            select = mask & next_date_valid if metric == "next_open_return" else mask
            result = distribution(values[select])
            output.append({"scope": scope, "source": source, "threshold": threshold,
                           "group": group, "label": LABELS.get(group, group),
                           "metric": metric, "metric_label": label, "group_rows": size,
                           "coverage_pct": result["n"] / size * 100, **result})


def summarize_scope(frame, scope, source, threshold, end, calendar, summaries, contrasts, matched, repetitions=500, intraday=None):
    groups = group_masks(frame, detailed=threshold == 2.0)
    if intraday is not None:
        summarize_intraday(frame, groups, scope, source, threshold, end, intraday)
    all_valid = np.ones(len(frame), dtype=bool)
    valid_by_h = {}
    for h in HORIZONS:
        valid_by_h[h] = valid_outcome(frame, h, end)
        all_valid &= valid_by_h[h]
    for group, mask in groups.items():
        size = int(mask.sum())
        if not size:
            continue
        stocks = int(frame.loc[mask, "code"].nunique())
        dates = int(frame.loc[mask, "day"].nunique())
        for h in HORIZONS:
            values = frame["return_{}".format(h)].to_numpy(dtype=float)
            for cohort, valid in (("available_horizon", valid_by_h[h]), ("all_horizons_complete", all_valid)):
                result = distribution(values[mask & valid])
                summaries.append({"scope": scope, "source": source, "threshold": threshold,
                                  "group": group, "label": LABELS.get(group, group), "horizon": h,
                                  "cohort": cohort, "group_rows": size, "group_stocks": stocks,
                                  "group_dates": dates, "coverage_pct": result["n"] / size * 100,
                                  **result})
    # Only pre-declared comparisons; exploratory subgroups do not get mined CIs.
    for a, b in CONTRASTS:
        if not groups[a].any() or not groups[b].any():
            continue
        for h in HORIZONS:
            base = {"scope": scope, "source": source, "threshold": threshold,
                    "group_a": a, "group_b": b, "horizon": h}
            contrasts.append({**base, **daily_contrast(frame, groups[a], groups[b], h, valid_by_h[h],
                                                       calendar, repetitions=repetitions)})
            # Source-specific and same-year duplicates are unnecessary for the
            # match table: source is already an exact matching key.
            if source == "all" and scope in ("overall", "discovery", "validation", "followup"):
                matched.append({**base, **matched_contrast(frame, groups[a], groups[b], h, valid_by_h[h])})


def write_csv(path, rows):
    columns = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    with Path(path).open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(clean_json(rows))


def quality_by_year_source(connection, threshold=2.0):
    """One SQL grouping scan, then tiny reason-count aggregation in Python.

    Eligible refers to volume-baseline eligibility, not price verification.
    These are engine reason codes before partition-boundary label purging.
    """
    fields = ["quality"] + ["reason_{}".format(h) for h in HORIZONS]
    columns = {row[1] for row in connection.execute("PRAGMA table_info(observations)")}
    if not set(fields).issubset(columns):
        return []
    select = "substr(date,1,4),source," + ",".join(fields)
    query = ("SELECT {},count(*) FROM observations WHERE eligible=1 AND threshold=? "
             "GROUP BY {}".format(select, select))
    totals, counts = Counter(), defaultdict(Counter)
    for result in connection.execute(query, (float(threshold),)):
        year, source, count = result[0], result[1], int(result[-1])
        totals[(year, source)] += count
        for field, value in zip(fields, result[2:-1]):
            counts[(year, source, field)][value or "missing"] += count
    output = []
    for (year, source, field), reasons in sorted(counts.items()):
        total = totals[(year, source)]
        for reason, count in sorted(reasons.items()):
            output.append({"year": int(year), "source": source, "threshold": threshold,
                           "category": "quality_eligible" if field == "quality" else field,
                           "reason": reason, "rows": count, "eligible_rows": total,
                           "share_pct": count / total * 100})
    return output


def load_calendar(path, frame):
    if path and Path(path).is_file():
        document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if isinstance(document, dict):
            document = document.get("dates", document.get("calendar", []))
        return sorted({int(day.replace("-", "")) for day in document}), "provided_local_calendar"
    return sorted(frame.day.unique().tolist()), "sample_date_union_fallback"


def run(database, output, calendar_path=None, repetitions=500):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    database = Path(database).resolve()
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA temp_store=MEMORY")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(observations)")}
    required = {"threshold", "eligible", "source", "pattern", "price_state", "code", "date",
                "first_direction", "decay", "prior20", "first_ratio", "repeat5", "streak",
                "event_to_close", "day_return", "next_open_return"}
    required.update("target_{}".format(h) for h in HORIZONS)
    required.update("return_{}".format(h) for h in HORIZONS)
    missing = required - columns
    if missing:
        raise ValueError("observations 缺少字段：" + ", ".join(sorted(missing)))
    sources = [row[0] for row in connection.execute("SELECT DISTINCT source FROM observations ORDER BY source") if row[0]]
    source_mapping = {name: i + 1 for i, name in enumerate(sources)}
    thresholds = [row[0] for row in connection.execute("SELECT DISTINCT threshold FROM observations ORDER BY threshold")]
    diagnostics = [{"threshold": row[0], "eligible": row[1], "rows": row[2], "stocks": row[3], "dates": row[4]}
                   for row in connection.execute("SELECT threshold,eligible,count(*),count(DISTINCT code),count(DISTINCT date) FROM observations GROUP BY threshold,eligible")]
    summaries, contrasts, matched, intraday = [], [], [], []
    calendar_kind = "unavailable"
    for threshold in thresholds:
        print("Loading threshold {}".format(threshold), flush=True)
        frame = load_frame(connection, threshold, source_mapping)
        if frame.empty:
            continue
        calendar, calendar_kind = load_calendar(calendar_path or database.parent / "calendar.json", frame)
        for scope, start, stop, end in scope_specs(frame):
            subset = frame.loc[(frame.day >= start) & (frame.day <= stop)]
            if subset.empty:
                continue
            cal = [day for day in calendar if start <= day <= stop]
            print("Summarizing {} threshold={} rows={}".format(scope, threshold, len(subset)), flush=True)
            summarize_scope(subset, scope, "all", threshold, end, cal, summaries, contrasts, matched,
                            repetitions, intraday)
            for source, number in source_mapping.items():
                source_rows = subset.loc[subset.source == number]
                if not source_rows.empty:
                    summarize_scope(source_rows, scope, source, threshold, end, cal,
                                    summaries, contrasts, matched, repetitions, intraday)
        del frame
    print("Aggregating main-threshold quality by year and source", flush=True)
    quality = quality_by_year_source(connection)
    connection.close()
    write_csv(output / "summary.csv", summaries)
    write_csv(output / "contrasts.csv", contrasts)
    write_csv(output / "matched.csv", matched)
    write_csv(output / "intraday.csv", intraday)
    write_csv(output / "quality_by_year_source.csv", quality)
    report = {"schema_version": 1, "database": str(database), "return_unit": "percent",
              "difference_unit": "percentage_points", "thresholds": thresholds,
              "horizons": HORIZONS, "calendar_kind": calendar_kind,
              "bootstrap": {"method": "circular moving calendar blocks of paired-date differences",
                            "block_days": 20, "repetitions": repetitions, "seed": 20261224,
                            "coverage": "95% percentile interval, descriptive, not multiplicity adjusted"},
              "matching": {"keys": ["stock", "calendar_quarter", "source", "prior20_bin", "first_ratio_bin", "first_direction"],
                           "trend_bins_pct": ["<-5", "[-5,5]", ">5"],
                           "ratio_bins": ["<3", "[3,5)", ">=5"],
                           "weight": "A sample-count weights fixed by pre-outcome common strata",
                           "limitations": "No causal interpretation; strict overlap may discard most A rows; no matched CI."},
              "diagnostics": diagnostics, "summaries": summaries, "contrasts": contrasts, "matched": matched,
              "intraday": intraday,
              "quality_by_year_source": quality,
              "elapsed_seconds": round(time.perf_counter() - started, 3)}
    (output / "report.json").write_text(json.dumps(clean_json(report), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    notes = """# 统计说明

- 原始收益与收益差分别以百分数和百分点表示。空未来收益不补零。
- available_horizon 使用该期限有效样本；all_horizons_complete 固定为 1/2/3/5/10 日均有效的同一组股票日。
- intraday 单列首事件收盘至当日收盘、当日开盘至收盘收益（有09:30竞价棒时采用其开盘）和下一日开盘相对当天收盘收益。早盘与尾盘事件距收盘的剩余时间不同，此表只描述实际路径，不代表相同持有期比较；下一开盘仍剔除跨分区目标日期。
- discovery 为 2023—2024，validation 为 2025，followup 为 2026。每个分区或年度表剔除目标日期越过期末的结果，overall 仅为全样本描述。
- contrasts 是两组同日样本各自先取均值，再对共同日期等权平均差。区间来自完整交易日序列上的 20 日循环移动块重采样（500 次，固定种子）。没有两组共同观测的日期保持缺失；少于 20 个共同日不报区间，少于 100 日标注短序列。
- 日期块保留同日市场共同波动及部分连续日期相关性，但并非同时对股票和日期做双向聚类；区间为描述性、不做多重比较校正，不能当作因果证明。
- 组间差是两类股票日的实际收益差，没有减去外部市场指数或行业基准，不称为指数超额收益。
- matched 按同股票、同季度、同来源、此前20日涨跌桶、首事件量倍桶、首事件方向寻找两组均存在的层。每层均值差按 A 组事前样本数加权；无共同层或无共同可观测结果的覆盖损失另列，不按未来收益挑匹配对象。
- held 为10:00之后未破事件低点且当天收盘不低于首早盘事件收盘；不表示盘中始终高于事件收盘。broken 优先归类，即使收盘后来反弹也仍属 broken。
- decay 为后14根平均标准化量比不高于早盘最大量比的一半；这是预固定探索阈值。未再触发2倍不自动等价于量能衰减。
- 首版研究来自当前本地股票文件，不保证包含完整退市历史。推导交易日历、未复权价格、来源切换及质量过滤都会影响代表性和有效样本量。
- quality_by_year_source 按主阈值2倍、年份和来源列出已满足成交量基准条件的股票日价格核验状态及各期限引擎缺失原因。这里不包含成交量基准不足等进入观察库之前的排除，reason计数也尚未叠加统计分区末的目标日期剔除。价格核验阈值是绝对元数，高价股或价格源精度差异可能造成非随机排除。
"""
    (output / "statistics-notes.md").write_text(notes.replace("（500 次", "（{} 次".format(repetitions)), encoding="utf-8")
    print(json.dumps({"summary_rows": len(summaries), "contrast_rows": len(contrasts),
                      "matched_rows": len(matched), "intraday_rows": len(intraday),
                      "seconds": report["elapsed_seconds"]}), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description="15分钟放量分组研究统计汇总")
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
