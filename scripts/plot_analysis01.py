"""Export reproducible research figures and compact tables from frozen summaries."""
import argparse
import csv
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("MPLCONFIGDIR", str(ROOT / ".cache/matplotlib"))
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
import numpy as np

SCOPES = {"discovery": "2023—2024", "validation": "2025", "followup": "2026"}
LABELS = {
    "early_only": "早盘放量、此后不再触发", "early_only_held": "早盘独立放量 · 守住",
    "early_only_faded": "早盘独立放量 · 回落", "early_only_broken": "早盘独立放量 · 跌破",
    "midday_first": "午间首次放量", "late_first": "尾盘首次放量",
    "early_late": "早盘与尾盘均放量", "none": "全天未触发",
}
COLORS = {"early_only_held": "#2563eb", "early_only_broken": "#d97706",
          "midday_first": "#8b5cf6", "late_first": "#059669"}


def find(rows, **fields):
    matched = [row for row in rows if all(row.get(key) == value for key, value in fields.items())]
    if len(matched) > 1:
        raise ValueError("ambiguous summary query: " + str(fields))
    return matched[0] if matched else {}


def number(value, digits=2):
    return "—" if value is None else ("{:,." + str(digits) + "f}").format(value)


def save(figure, directory, name):
    figure.savefig(directory / (name + ".png"), dpi=180, bbox_inches="tight", facecolor="white")
    figure.savefig(directory / (name + ".svg"), bbox_inches="tight", facecolor="white")
    plt.close(figure)


def run(directory):
    report = json.loads((directory / "statistics/report.json").read_text(encoding="utf-8"))
    summaries, contrasts = report["summaries"], report["contrasts"]
    figures = directory / "figures"
    figures.mkdir(exist_ok=True)
    for candidate in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/simhei.ttf")):
        if candidate.is_file():
            font_manager.fontManager.addfont(str(candidate))
            plt.rcParams["font.family"] = font_manager.FontProperties(fname=str(candidate)).get_name()
            break
    plt.rcParams.update({"axes.unicode_minus": False, "font.size": 10,
                         "axes.spines.top": False, "axes.spines.right": False,
                         "axes.edgecolor": "#cbd5e1", "text.color": "#1e293b",
                         "axes.labelcolor": "#475569", "xtick.color": "#475569",
                         "ytick.color": "#475569", "svg.fonttype": "none"})
    horizons = [1, 2, 3, 5, 10]
    figure, axes = plt.subplots(1, 3, figsize=(14, 5.1), sharey=True)
    for axis, (scope, title) in zip(axes, SCOPES.items()):
        for group, color in COLORS.items():
            rows = [find(summaries, threshold=2., source="all", scope=scope, group=group,
                         cohort="all_horizons_complete", horizon=h) for h in horizons]
            axis.plot(horizons, [row.get("mean", np.nan) for row in rows], marker="o", lw=2,
                      color=color, label=LABELS[group])
        axis.set_title(title, fontweight="bold")
        axis.axhline(0, color="#94a3b8", lw=.9, ls="--")
        axis.set_xticks(horizons)
        axis.set_xlabel("当天收盘后的市场交易日")
        axis.grid(axis="y", alpha=.18)
    axes[0].set_ylabel("平均价格收益（%）")
    figure.suptitle("15 分钟放量后，价格表现是否延续？", fontsize=17, fontweight="bold", y=1.02)
    handles, labels = axes[0].get_legend_handles_labels()
    figure.legend(handles, labels, loc="lower center", ncol=4, bbox_to_anchor=(.5, -.045), frameon=False)
    figure.text(.5, -.09, "2 倍阈值；各组固定为 1/2/3/5/10 日均有效样本；来源合并。组间均值差不代表因果或可实现策略收益。", ha="center", fontsize=9, color="#64748b")
    figure.tight_layout()
    save(figure, figures, "forward_returns")

    figure, axes = plt.subplots(1, 3, figsize=(14, 5.4), sharey=True)
    comparisons = [("early_only", "late_first", "早盘独立 − 尾盘首次"),
                   ("midday_first", "late_first", "午间首次 − 尾盘首次"),
                   ("early_only_held", "early_only_broken", "早盘守住 − 早盘跌破")]
    for axis, (a, b, title) in zip(axes, comparisons):
        for y, (scope, label) in enumerate(SCOPES.items()):
            row = find(contrasts, threshold=2., source="all", scope=scope, group_a=a, group_b=b, horizon=5)
            value, low, high = row.get("difference_pp"), row.get("ci_low_pp"), row.get("ci_high_pp")
            if value is not None:
                axis.scatter(value, 2 - y, color="#2563eb", s=45, zorder=3)
                if low is not None and high is not None:
                    axis.hlines(2 - y, low, high, color="#2563eb", linewidth=2)
                axis.annotate(number(value) + " pp", (value, 2 - y), xytext=(0, 13),
                              textcoords="offset points", ha="center", fontsize=10)
        axis.axvline(0, color="#94a3b8", lw=1, ls="--")
        axis.set_title(title, fontsize=12, fontweight="bold")
        axis.set_ylim(-.5, 2.6)
        axis.set_yticks([2, 1, 0], list(SCOPES.values()))
        axis.set_xlabel("未来 5 日收益差（百分点）")
        axis.grid(axis="x", alpha=.16)
    figure.suptitle("同一天发生的不同放量形态，后续收益差", fontsize=17, fontweight="bold", y=1.02)
    figure.text(.5, -.025, "同日先取组均值，再按共同日期等权；20 交易日块 bootstrap、500 次、95% 描述区间；未作多重比较校正。", ha="center", fontsize=9, color="#64748b")
    figure.tight_layout()
    save(figure, figures, "same_day_contrasts")

    figure, axes = plt.subplots(1, 3, figsize=(14, 5.1), sharey=True)
    for axis, (scope, title) in zip(axes, SCOPES.items()):
        for a, b, label in comparisons[:2]:
            rows = [find(contrasts, threshold=2., source="all", scope=scope,
                         group_a=a, group_b=b, horizon=h) for h in horizons]
            mean = [row.get("difference_pp", np.nan) for row in rows]
            low = [row.get("ci_low_pp", np.nan) for row in rows]
            high = [row.get("ci_high_pp", np.nan) for row in rows]
            axis.plot(horizons, mean, marker="o", label=label, lw=2)
            if all(value is not None for value in low + high):
                axis.fill_between(horizons, low, high, alpha=.12)
        axis.axhline(0, color="#94a3b8", lw=.9, ls="--")
        axis.set_title(title, fontweight="bold")
        axis.set_xticks(horizons)
        axis.set_xlabel("当天收盘后的市场交易日")
        axis.grid(axis="y", alpha=.18)
    axes[0].set_ylabel("相对尾盘首次放量的收益差（百分点）")
    figure.suptitle("早盘与午间放量的相对表现：短期和多日并不相同", fontsize=17, fontweight="bold", y=1.03)
    handles, labels = axes[0].get_legend_handles_labels()
    figure.legend(handles, labels, loc="lower center", ncol=2, bbox_to_anchor=(.5, -.05), frameon=False)
    figure.text(.5, -.095, "2 倍阈值；同日等权差及 95% 日期块描述区间；各期限有效样本不同，另做全期限共同样本检查。", ha="center", fontsize=9, color="#64748b")
    figure.tight_layout()
    save(figure, figures, "timing_by_horizon")

    figure, axes = plt.subplots(1, 3, figsize=(14, 4.8), sharey=True)
    for axis, (scope, title) in zip(axes, SCOPES.items()):
        for a, b, label in comparisons[:2]:
            xs, means, lows, highs = [], [], [], []
            for threshold in (1.5, 2., 3.):
                row = find(contrasts, threshold=threshold, source="all", scope=scope, group_a=a, group_b=b, horizon=5)
                if row.get("difference_pp") is not None:
                    xs.append(threshold)
                    means.append(row["difference_pp"])
                    lows.append(row.get("ci_low_pp"))
                    highs.append(row.get("ci_high_pp"))
            axis.plot(xs, means, marker="o", label=label, lw=2)
            if all(value is not None for value in lows + highs):
                axis.fill_between(xs, lows, highs, alpha=.11)
        axis.axhline(0, color="#94a3b8", lw=.9, ls="--")
        axis.set_title(title, fontweight="bold")
        axis.set_xticks([1.5, 2., 3.])
        axis.set_xlabel("相同槽位历史量中位数的倍数")
        axis.grid(axis="y", alpha=.16)
    axes[0].set_ylabel("未来 5 日同日等权收益差（百分点）")
    figure.suptitle("预先固定的放量阈值敏感性检查", fontsize=17, fontweight="bold", y=1.03)
    handles, labels = axes[0].get_legend_handles_labels()
    figure.legend(handles, labels, loc="lower center", ncol=2, bbox_to_anchor=(.5, -.05), frameon=False)
    figure.tight_layout()
    save(figure, figures, "threshold_sensitivity")

    lines = ["# 分析 1：自动生成的结果表", "", "以下收益以事件日收盘为起点，单位为 %；差值单位为百分点。主阈值 2 倍。", ""]
    for scope, label in SCOPES.items():
        lines += ["## " + label, "", "各期限分别使用有效样本；括号内为有效股票日数。", "",
                  "| 放量形态 | 未来1日均值（n） | 未来5日均值（n） | 未来10日均值（n） | 5日中位数 | 5日正收益占比 | 5日覆盖率 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for group in LABELS:
            rows = [find(summaries, threshold=2., source="all", scope=scope, group=group,
                         cohort="available_horizon", horizon=h) for h in (1, 5, 10)]
            cells = [LABELS[group]] + [number(row.get("mean")) + "（" + number(row.get("n"), 0) + "）" for row in rows]
            cells += [number(rows[1].get("median")), number(rows[1].get("positive_pct")) + "%", number(rows[1].get("coverage_pct")) + "%"]
            lines += ["| " + " | ".join(cells) + " |"]
        lines += ["", "### 同日等权比较", "", "| 对比（A−B） | 期限 | 差值（pp） | 95%描述区间 | 共同日期数 |", "|---|---:|---:|---|---:|"]
        for a, b, title in comparisons:
            for horizon in (1, 5, 10):
                row = find(contrasts, threshold=2., source="all", scope=scope, group_a=a, group_b=b, horizon=horizon)
                lines += ["| {} | {}日 | {} | [{}, {}] | {} |".format(title, horizon, number(row.get("difference_pp")), number(row.get("ci_low_pp")), number(row.get("ci_high_pp")), number(row.get("paired_days"), 0))]
        lines += ["", "### 同股、同季度等条件匹配", "", "| 对比（A−B） | 5日差值（pp） | A组匹配覆盖率 | B组匹配覆盖率 | 有结果的A权重占比 |", "|---|---:|---:|---:|---:|"]
        for a, b, title in comparisons:
            row = find(report["matched"], threshold=2., source="all", scope=scope, group_a=a, group_b=b, horizon=5)
            lines += ["| {} | {} | {}% | {}% | {}% |".format(title, number(row.get("difference_pp")), number(row.get("coverage_a_pct")), number(row.get("coverage_b_pct")), number(row.get("a_weight_with_both_outcomes_pct")))]
        lines += [""]
    (directory / "result-tables.md").write_text("\n".join(lines), encoding="utf-8")
    print("Exported 4 figures (PNG/SVG) and result-tables.md", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / "artifacts/analysis01/full")
    run(parser.parse_args().directory)
