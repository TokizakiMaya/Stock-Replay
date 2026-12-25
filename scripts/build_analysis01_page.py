# -*- coding: utf-8 -*-
"""Build an offline, self-contained viewer for completed analysis-01 outputs."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCOPES = {"overall", "discovery", "validation", "followup"}
SOURCES = {"all", "tick", "sina"}
GROUPS = {"all", "early_only", "early_only_held", "early_only_faded", "early_only_broken",
          "midday_first", "late_first", "early_late", "early_other", "other_first", "none"}
SHARED_FIELDS = "scope source threshold horizon group group_a group_b".split()
SUMMARY_FIELDS = SHARED_FIELDS + "cohort group_rows group_stocks group_dates n coverage_pct mean median positive_pct".split()
CONTRAST_FIELDS = SHARED_FIELDS + "n_a n_b paired_days difference_pp ci_low_pp ci_high_pp ci_status mean_a_paired_days mean_b_paired_days".split()
MATCHED_FIELDS = SHARED_FIELDS + "eligible_a eligible_b overlap_a overlap_b overlap_strata valid_a valid_b mean_a mean_b difference_pp coverage_a_pct coverage_b_pct a_weight_with_both_outcomes_pct".split()
INTRADAY_FIELDS = SHARED_FIELDS + "metric group_rows n coverage_pct mean median positive_pct".split()


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object: " + str(path))
    return value


def compact_rows(rows, fields, groups=False, intraday=False):
    result = []
    for row in rows:
        if row.get("scope") not in SCOPES or row.get("source") not in SOURCES:
            continue
        if groups and row.get("group") not in GROUPS:
            continue
        if intraday and row.get("metric") != "event_to_close":
            continue
        result.append({field: row[field] for field in fields if field in row})
    return result


def build_page(run_dir, output=None):
    run_dir = Path(run_dir).resolve()
    report = read_object(run_dir / "statistics" / "report.json")
    diagnostics = read_object(run_dir / "diagnostics.json")
    manifest = read_object(run_dir / "manifest.json")
    specification = manifest.get("specification", {})
    insights_path = run_dir / "insights.json"
    insights = read_object(insights_path) if insights_path.is_file() else None
    payload = {
        "metadata": {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "finished_utc": manifest.get("finished_utc"), "status": manifest.get("status"),
            "pilot": bool(specification.get("pilot")), "stocks": diagnostics.get("stocks_completed", manifest.get("stocks_completed")),
            "universe": specification.get("universe_count"), "baseline": specification.get("baseline", 20),
            "source_unchanged": manifest.get("source_stats_unchanged_after_run"),
            "bootstrap": report.get("bootstrap", {}), "thresholds": report.get("thresholds", [1.5, 2.0, 3.0]),
        },
        "summaries": compact_rows(report["summaries"], SUMMARY_FIELDS, groups=True),
        "contrasts": compact_rows(report["contrasts"], CONTRAST_FIELDS),
        "matched": compact_rows(report["matched"], MATCHED_FIELDS),
        "intraday": compact_rows(report.get("intraday", []), INTRADAY_FIELDS, groups=True, intraday=True),
        "diagnostics": {key: value for key, value in diagnostics.items()
                        if key in {"totals", "exclusions", "quality_eligible_days", "file_error_count"}
                        or key.startswith("outcome_reasons_")},
        "insights": insights,
    }
    # Data is never executable markup: escape the script end delimiter and render
    # optional researcher text through textContent, including when opened offline.
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    serialized = serialized.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    html = HTML.replace("__ANALYSIS_DATA__", serialized)
    output = Path(output).resolve() if output else run_dir / "report.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(html, encoding="utf-8")
    temporary.replace(output)
    return output


HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#f5f7fa"><title>分析 1 · 放量时点与后续价格</title>
<style>
:root{color-scheme:light;--ink:#192b3c;--muted:#6e7d8e;--line:#e5ebf2;--blue:#416ba8;--pale:#f2f6fc;--red:#c85158;--green:#108570;--bg:#f5f7fa}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.65 "Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}header{height:72px;display:flex;align-items:center;justify-content:space-between;gap:20px;padding:0 max(26px,calc((100vw - 1380px)/2));border-bottom:1px solid var(--line);background:white}.brand{font-size:18px;font-weight:700;letter-spacing:-.3px}.brand small{font-size:11px;color:var(--muted);font-weight:400;letter-spacing:1px;margin-left:13px}.button{display:inline-flex;padding:7px 14px;align-items:center;border:1px solid #dfe8f5;background:var(--pale);color:var(--blue);border-radius:6px;white-space:nowrap;font-size:12px}.page{max-width:1380px;margin:auto;padding:35px 26px 40px}.intro{display:flex;justify-content:space-between;align-items:flex-end;gap:20px;margin-bottom:23px}.eyebrow{font-size:10px;letter-spacing:1.8px;color:#8192a7;font-weight:700;text-transform:uppercase}h1{font-weight:650;line-height:1.35;font-size:29px;letter-spacing:.2px;margin:9px 0 10px}h2{font-size:18px;margin:0;font-weight:650}h3{font-size:14px;margin:0 0 10px}.lead{color:var(--muted);font-size:13px;max-width:860px;margin:0}.stamp{color:var(--muted);font-size:11px;text-align:right;white-space:nowrap}.notice{padding:14px 18px;border:1px solid #ead8b1;border-radius:8px;background:#fff9ee;color:#806132;margin-bottom:18px}.notice.info{background:#edf4ff;border-color:#d6e3fa;color:#3f608b}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:15px;margin-bottom:20px}.metric{padding:20px 21px;background:#fff;border:1px solid var(--line);border-radius:10px}.metric>span{font-size:12px;color:var(--muted);display:block}.metric strong{display:block;font-size:28px;font-weight:650;line-height:1.4;margin:5px 0;font-variant-numeric:tabular-nums}.metric small{display:block;color:#8592a1;font-size:10px}.panel{background:#fff;border:1px solid var(--line);border-radius:10px;margin-bottom:19px;overflow:hidden}.panel-head{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;padding:22px 23px 15px}.panel-head p{font-size:12px;color:var(--muted);margin:7px 0 0;max-width:1000px}.panel-body{padding:0 23px 20px}.filters{display:grid;grid-template-columns:1fr 1.3fr 1.15fr 1fr 1.65fr;gap:14px;padding:20px 23px 15px;background:#fff}.filter label{display:block;color:#6f7e8f;font-size:11px;margin-bottom:6px}.filter select{width:100%;font:inherit;font-size:12px;border:1px solid #dce5ef;background:#fbfcfe;border-radius:6px;min-height:39px;padding:7px 9px;color:#253b53;cursor:pointer}.filter select:focus-visible,a:focus-visible,summary:focus-visible{outline:2px solid #759bd3;outline-offset:3px}.filter-caption{padding:0 23px 16px;color:#8090a3;font-size:11px;border-bottom:1px solid var(--line)}.current-context{display:flex;gap:7px;flex-wrap:wrap;padding:17px 23px 4px}.chip{color:#516a8d;background:#f1f5fb;border:1px solid #e4ebf5;font-size:10px;padding:3px 8px;border-radius:5px}.legend{font-size:10px;color:var(--muted);white-space:nowrap;padding-top:4px}.positive{color:var(--red)!important}.negative{color:var(--green)!important}.table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}th,td{text-align:right;padding:12px 17px;border-top:1px solid #edf1f6;white-space:nowrap}th{font-size:11px;background:#f8fafc;color:#758499;font-weight:500}th:first-child,td:first-child{text-align:left;padding-left:23px}td:first-child{color:#344c69}tbody tr:hover{background:#fafcff}tbody tr.total{background:#f7f9fc}tbody tr.subgroup td:first-child{padding-left:38px;font-size:11px;color:#6e7d8e}.group-note{display:block;font-size:10px;color:#93a0af;font-weight:400}.table-foot{color:#7f8e9f;font-size:11px;padding:13px 23px 16px;border-top:1px solid #edf1f6}.number{font-weight:600}.pair{min-width:235px;white-space:normal;line-height:1.6}.pair small{display:block;color:#8a98a9;font-size:10px}.blank{padding:28px 23px;color:#7a899b;font-size:13px;text-align:center}.null{color:#a4adba}.caution{font-size:10px;color:#a58148;display:block}.definitions{display:grid;grid-template-columns:1fr 1fr;gap:22px}.definitions p,.definitions li{font-size:12px;color:#6c7d8f}.definitions p{margin:6px 0}.definitions ul{padding-left:18px;margin:5px 0}details>summary{padding:18px 23px;cursor:pointer;font-size:14px;font-weight:600}details .panel-body{padding-top:4px}.data-grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.small-table th,.small-table td{padding:8px 12px;font-size:11px}.small-table th:first-child,.small-table td:first-child{padding-left:0;white-space:normal}.small-table th{background:white}.quality-title{display:flex;justify-content:space-between;gap:10px;align-items:center;margin-bottom:7px}.quality-title h3{margin:0}.quality-title small{color:#8b98a8;font-size:10px}.research-text{padding:0 23px 20px}.research-text p{color:#4d637c;font-size:13px;white-space:pre-line;margin:10px 0}.research-text ul{padding-left:20px;color:#60758c;font-size:12px}.research-text li{margin:6px 0;white-space:pre-line}footer{display:flex;justify-content:space-between;gap:15px;color:#94a0af;font-size:10px;padding:9px 2px}noscript{display:block;padding:30px;color:#805d31}[hidden]{display:none!important}@media(max-width:1050px){.filters{grid-template-columns:repeat(3,1fr)}.metrics{gap:10px}.metric{padding:16px}.metric strong{font-size:24px}.intro{align-items:flex-start}.stamp{font-size:10px}h1{font-size:25px}}@media(max-width:740px){header{height:65px;padding:0 18px}.brand small{display:none}.page{padding:24px 13px}.intro{display:block}h1{font-size:23px}.stamp{text-align:left;margin-top:12px}.metrics{grid-template-columns:repeat(2,1fr)}.filters{grid-template-columns:repeat(2,1fr);padding:18px 16px}.filter:last-child{grid-column:1/-1}.panel-head{padding:20px 16px 13px}.panel-head .legend{display:none}.panel-body{padding:0 16px 18px}.definitions,.data-grid{grid-template-columns:1fr}.current-context,.filter-caption,.table-foot{padding-left:16px;padding-right:16px}th,td{padding:11px 13px}th:first-child,td:first-child{padding-left:16px}tbody tr.subgroup td:first-child{padding-left:27px}footer{flex-direction:column;gap:4px}.research-text{padding:0 16px 18px}details>summary{padding:17px 16px}}
</style>
</head><body>
<header><a class="brand" href="/">Stock Replay <small>本地行情研究</small></a><a class="button" href="/">← 返回 K 线与回放</a></header>
<main class="page">
<div class="intro"><div><span class="eyebrow">分析 01 · 15 分钟 K 线</span><h1>放量时点与后续价格表现</h1><p class="lead">观察上午 10:00 前、午间与尾盘的放量，比较当天走势和随后 1—10 个市场交易日的价格分布。</p></div><div class="stamp" id="stamp"></div></div>
<div class="notice" id="run-notice" hidden></div>
<div class="metrics"><div class="metric"><span>已验证股票</span><strong id="stocks">—</strong><small id="universe-note">本地可用股票文件</small></div><div class="metric"><span>可分类股票日</span><strong id="eligible">—</strong><small>每只股票每天计一次，不重复乘阈值</small></div><div class="metric"><span>当前分组有效样本</span><strong id="valid-samples">—</strong><small id="valid-note">随下方筛选变化</small></div><div class="metric"><span>当前结果覆盖率</span><strong id="coverage">—</strong><small>有效结果 / 当前范围可分类股票日</small></div></div>
<section class="panel" id="insights-panel" hidden><div class="panel-head"><div><span class="eyebrow">研究记录</span><h2 id="insights-title">本次验证观察</h2></div></div><div class="research-text"><p id="insights-summary"></p><ul id="insights-findings"></ul><div id="insights-limitations"></div></div></section>
<section class="panel" aria-label="筛选与后续收益">
<div class="filters">
<div class="filter"><label for="threshold">放量阈值</label><select id="threshold"><option value="1.5">1.5 倍 · 敏感性</option><option value="2" selected>2 倍 · 主分析</option><option value="3">3 倍 · 敏感性</option></select></div>
<div class="filter"><label for="scope">研究时期</label><select id="scope"><option value="overall">全样本 · 描述统计</option><option value="discovery">2023—2024 · 探索</option><option value="validation" selected>2025 · 验证</option><option value="followup">2026 · 延续观察</option></select></div>
<div class="filter"><label for="source">分钟数据来源</label><select id="source"><option value="all">合并来源</option><option value="tick">逐笔成交聚合</option><option value="sina">新浪分钟数据</option></select></div>
<div class="filter"><label for="horizon">观察期限</label><select id="horizon"><option value="1">后 1 个交易日</option><option value="2">后 2 个交易日</option><option value="3">后 3 个交易日</option><option value="5" selected>后 5 个交易日</option><option value="10">后 10 个交易日</option></select></div>
<div class="filter"><label for="cohort">收益分布样本</label><select id="cohort"><option value="available_horizon">该期限有有效结果的样本</option><option value="all_horizons_complete">1 / 2 / 3 / 5 / 10 日均有效的同一批样本</option></select></div>
</div><div class="filter-caption">每次筛选都展示固定规则得到的统计。主阈值预设为 2 倍；1.5 倍、3 倍用于检查定义变化，不按结果选择最优阈值。</div>
<div class="current-context" id="context" aria-live="polite"></div>
<div class="panel-head"><div><h2 id="return-title">后续收盘价格变化</h2><p id="cohort-description"></p></div><span class="legend"><span class="positive">红色为正</span> · <span class="negative">绿色为负</span> · — 表示无有效值</span></div>
<div class="table-wrap"><table aria-label="后续收益分布"><thead><tr><th>放量场景</th><th>可分类股票日</th><th>有效样本</th><th>覆盖率</th><th>平均收益</th><th>收益中位数</th><th>正收益占比</th></tr></thead><tbody id="summary-body"></tbody></table></div>
<div class="table-foot">收益 = 后续第 k 个市场交易日收盘 / 事件日收盘 − 1。按股票日统计，未扣费用，也不代表信号出现时可以按事件日收盘成交。价格状态的三行是“早盘独立放量”的子集，不能与总行相加。</div>
</section>
<section class="panel"><div class="panel-head"><div><h2>当天：首次放量之后</h2><p>首根放量棒收盘 → 当天收盘的变化。独立展示当天可观察结果，不使用后续期限或共同样本开关筛选；15:00 才首次放量时留空。</p></div></div><div class="table-wrap"><table aria-label="当天事件后价格变化"><thead><tr><th>放量场景</th><th>可分类股票日</th><th>有效样本</th><th>覆盖率</th><th>平均变化</th><th>变化中位数</th><th>上涨占比</th></tr></thead><tbody id="intraday-body"></tbody></table></div><div class="table-foot">“全天未触发”没有事件价格，因此这项指标为空。不同首次放量时间到收盘的剩余时长不同，这张表不能视为等长持有期比较。</div></section>
<section class="panel"><div class="panel-head"><div><h2>预先指定的场景对比</h2><p>同一天分别计算 A、B 组均值，再对两组同时有结果的日期等权平均。差值为 A − B，单位为百分点；按当前期限有效样本计算，不随共同样本开关改变。</p></div></div><div class="table-wrap"><table aria-label="同日等权差值"><thead><tr><th>对比场景 A − B</th><th>有效样本 A / B</th><th>共同日期</th><th>同日等权差</th><th>95% 描述区间</th></tr></thead><tbody id="contrast-body"></tbody></table></div><div class="table-foot" id="bootstrap-note"></div></section>
<section class="panel"><div class="panel-head"><div><h2>相似历史背景下的对照</h2><p>在同股票、同季度、同来源、此前 20 日涨跌分箱、放量倍数分箱及首放量棒方向相同的分层中比较。分层与权重依据事前特征确定；按当前期限计算，不随共同样本开关改变。</p></div></div><div class="table-wrap"><table aria-label="匹配分层对照"><thead><tr><th>对比场景 A − B</th><th>有效样本 A / B</th><th>共同分层覆盖 A / B</th><th>未进入共同分层 A / B</th><th>有双侧结果的 A 权重</th><th>加权差值</th></tr></thead><tbody id="matched-body"></tbody></table></div><div class="table-foot">覆盖率 = 进入双方共有分层的股票日 / 该组可分类股票日；“有双侧结果的 A 权重”进一步反映收益缺失。未匹配样本保留在基础统计中。匹配不产生因果解释，也没有另行计算匹配置信区间。</div></section>
<details class="panel" open><summary>规则与解释边界</summary><div class="panel-body definitions"><div><h3>事件定义</h3><ul><li>量比 = 当前 15 分钟量 / 此前连续 20 个市场交易日同一时段成交量中位数。当前日不进入基准；16 根常规棒完整、同来源且标记不复权才参与分类。</li><li>时间是 K 线结束标签：早盘为 09:45、10:00；午间首次为 11:15—14:00 的六根棒；尾盘为 14:45、15:00。09:30 竞价量不触发常规事件，也不计入早尾成交量占比。</li><li>早盘独立放量要求 10:00 后所有常规棒均未再次达到阈值；早尾均放量优先归入早尾组。完整分类要到收盘后才能确认。</li></ul></div><div><h3>价格与统计边界</h3><ul><li>早盘价格状态参考首根早盘事件：10:00 后任一低点低于事件低点即“破位”；未破位且当日收盘不低于事件收盘为“守住”，其余为“回落”。“守住”不代表盘中始终高于事件收盘。</li><li>后续窗口不能跳过缺失交易日；中间日缺槽、来源切换、缺日 K 或价格基准核验失败则留空。分时期结果排除跨分期边界的未来窗口。</li><li>历史样本描述相关性，不证明放量时点导致之后涨跌。存在市场背景、存续股票范围、数据来源变化及重复检验影响；正收益占比不是可交易胜率。</li></ul></div></div></details>
<details class="panel"><summary>数据检查与缺失结果</summary><div class="panel-body"><p class="lead" style="margin-bottom:18px">下列数量来自整次运行，不随时期、来源及共同样本筛选变化；右表只随观察期限变化。事件保留，缺失收益不补零。</p><div class="data-grid"><div><div class="quality-title"><h3>事件分类排除原因</h3><small>按股票日</small></div><table class="small-table"><thead><tr><th>原因</th><th>数量</th></tr></thead><tbody id="exclusions-body"></tbody></table><div class="quality-title" style="margin-top:18px"><h3>可分类日的价格核验</h3><small>影响跨日结果</small></div><table class="small-table"><tbody id="quality-body"></tbody></table></div><div><div class="quality-title"><h3 id="missing-title">后续结果可用性</h3><small>完整分类样本</small></div><table class="small-table"><thead><tr><th>结果 / 缺失原因</th><th>数量</th></tr></thead><tbody id="reasons-body"></tbody></table></div></div></div></details>
<footer><span>Stock Replay · 本地只读研究 · 页面可离线打开</span><span>市场日历由本地多只股票记录推导，非交易所官方日历。</span></footer>
<noscript>请启用浏览器 JavaScript，以显示本页内嵌的统计数据。页面不需要网络连接。</noscript>
</main>
<script id="analysis-data" type="application/json">__ANALYSIS_DATA__</script>
<script>
'use strict';
const DATA=JSON.parse(document.getElementById('analysis-data').textContent);
const $=id=>document.getElementById(id);
const labels={all:'全部可分类股票日',early_only:'早盘独立放量',early_only_held:'早盘独放 · 守住',early_only_faded:'早盘独放 · 回落',early_only_broken:'早盘独放 · 破位',midday_first:'午间首次放量',late_first:'尾盘首次放量',early_late:'早盘与尾盘均放量',early_other:'早盘及其他后续时段放量',other_first:'其他时段首次放量',none:'全天未触发',early_only_held_decay:'早盘独放 · 守住且量衰减',early_only_broken_decay:'早盘独放 · 破位且量衰减'};
const order=['early_only','early_only_held','early_only_faded','early_only_broken','midday_first','late_first','early_late','early_other','other_first','none','all'];
const notes={early_only:'10:00 后未再次触发',midday_first:'首触发结束标签 11:15—14:00',late_first:'首触发结束标签 14:45 / 15:00',early_other:'后续再放量，但尾盘未触发',other_first:'首次在早盘后段或尾盘前段',none:'16 根常规棒均未达到阈值'};
const scopes={overall:'全样本描述',discovery:'2023—2024 探索',validation:'2025 验证',followup:'2026 延续观察'};
const sources={all:'合并来源',tick:'逐笔成交聚合',sina:'新浪分钟数据'};
const reasons={ok:'结果有效',verified:'价格核验通过',insufficient_consecutive_same_source_history:'不足连续 20 日完整同源历史',incomplete_regular_slots:'常规时段缺槽',conflict_or_invalid:'冲突或无效记录',mixed_or_unknown_source:'日内来源混合或未知',adjusted_minutes:'分钟记录不是不复权口径',zero_or_invalid_volume_baseline:'同槽位基准为零或无效',ohl_mismatch:'开盘 / 最高 / 最低价与日 K 不符',close_mismatch:'收盘价与日 K 不符',reference_mismatch:'疑似除权或昨收参考基准不一致',missing_daily:'缺少日 K 交叉核验',reference_unavailable:'缺少昨收参考基准',incomplete_minutes:'分钟记录不完整',daily_conflict:'日 K 数据冲突',auction_basis_mismatch:'竞价来源或复权口径不一致',future_missing_or_incomplete:'未来窗口存在缺日或缺槽',future_source_change:'未来窗口发生来源切换',end_of_calendar:'数据末端缺少未来交易日'};
const integer=value=>Number.isFinite(value)?new Intl.NumberFormat('zh-CN',{maximumFractionDigits:0}).format(value):'—';
const percent=(value,signed=false)=>Number.isFinite(value)?(signed&&value>0?'+':'')+value.toFixed(2)+'%':'—';
const points=value=>Number.isFinite(value)?(value>0?'+':'')+value.toFixed(2):'—';
function node(tag,text,className){const n=document.createElement(tag);if(text!==undefined&&text!==null)n.textContent=text;if(className)n.className=className;return n;}
function cell(text,className){return node('td',text,className);}
function amount(value,isReturn=false){return cell(percent(value,isReturn),isReturn&&Number.isFinite(value)?value>0?'positive number':value<0?'negative number':'number':Number.isFinite(value)?'':'null');}
function difference(value){return cell(Number.isFinite(value)?points(value)+' 个百分点':'—',value>0?'positive number':value<0?'negative number':'null');}
function empty(body,columns,text){const tr=node('tr');const td=cell(text,'blank');td.colSpan=columns;tr.append(td);body.append(tr);}
function selection(){return {threshold:Number($('threshold').value),scope:$('scope').value,source:$('source').value,horizon:Number($('horizon').value),cohort:$('cohort').value};}
function matches(row,s){return row.threshold===s.threshold&&row.scope===s.scope&&row.source===s.source;}
function groupCell(group){const td=cell(labels[group]||'其他预定分组');if(notes[group])td.append(node('small',notes[group],'group-note'));return td;}
function distribution(body,rows){body.replaceChildren();const byGroup=new Map(rows.map(r=>[r.group,r]));for(const group of order){const r=byGroup.get(group);const tr=node('tr');if(group==='all')tr.className='total';else if(group.startsWith('early_only_'))tr.className='subgroup';tr.append(groupCell(group),cell(integer(r?r.group_rows:0)),cell(integer(r?r.n:0)),amount(r?r.coverage_pct:null),amount(r?r.mean:null,true),amount(r?r.median:null,true),amount(r?r.positive_pct:null));body.append(tr);}}
function pairCell(r){const td=cell(null,'pair');td.append(node('span',labels[r.group_a]||'预定 A 组'),node('small','减去 '+(labels[r.group_b]||'预定 B 组')));return td;}
function reasonName(key){if(reasons[key])return reasons[key];if(key.startsWith('current_'))return '事件日：'+reasonName(key.slice(8));if(key.startsWith('future_'))return '未来窗口：'+reasonName(key.slice(7));return '其他核验原因';}
function reasonTable(id,counts){const body=$(id);body.replaceChildren();const rows=Object.entries(counts||{}).sort((a,b)=>b[1]-a[1]);for(const [key,value] of rows){const tr=node('tr');tr.append(cell(reasonName(key)),cell(integer(value)));body.append(tr);}if(!rows.length)empty(body,2,'没有记录到此类排除');}
function render(){const s=selection();const summaries=DATA.summaries.filter(r=>matches(r,s)&&r.horizon===s.horizon&&r.cohort===s.cohort);distribution($('summary-body'),summaries);distribution($('intraday-body'),DATA.intraday.filter(r=>matches(r,s)));
const all=summaries.find(r=>r.group==='all');$('valid-samples').textContent=integer(all?all.n:0);$('coverage').textContent=percent(all?all.coverage_pct:null);$('valid-note').textContent=scopes[s.scope]+' · 后 '+s.horizon+' 个交易日';$('return-title').textContent='后 '+s.horizon+' 个市场交易日：收盘价格变化';$('cohort-description').textContent=s.cohort==='all_horizons_complete'?'只使用 1、2、3、5、10 日结果全部有效的同一批股票日，切换期限时样本保持一致。':'每个期限分别使用有有效结果的股票日；切换期限后样本数量可能变化。';$('context').replaceChildren(...[s.threshold+' 倍阈值',scopes[s.scope],sources[s.source],s.cohort==='all_horizons_complete'?'全期限共同样本':'当前期限有效样本'].map(t=>node('span',t,'chip')));
const contrasts=DATA.contrasts.filter(r=>matches(r,s)&&r.horizon===s.horizon);const cb=$('contrast-body');cb.replaceChildren();for(const r of contrasts){const tr=node('tr');const ci=cell(Number.isFinite(r.ci_low_pp)&&Number.isFinite(r.ci_high_pp)?'['+points(r.ci_low_pp)+', '+points(r.ci_high_pp)+']':'—');if(r.ci_status==='short_series')ci.append(node('small',Number.isFinite(r.ci_low_pp)?'共同日期较少，区间不稳定':'共同日期不足，未估计区间','caution'));tr.append(pairCell(r),cell(integer(r.n_a)+' / '+integer(r.n_b)),cell(integer(r.paired_days)),difference(r.difference_pp),ci);cb.append(tr);}if(!contrasts.length)empty(cb,5,'此筛选下没有两组均出现的预定对比。');
const mb=$('matched-body');mb.replaceChildren();const matched=DATA.matched.filter(r=>matches(r,s)&&r.horizon===s.horizon);for(const r of matched){const tr=node('tr');tr.append(pairCell(r),cell(integer(r.valid_a)+' / '+integer(r.valid_b)),cell(percent(r.coverage_a_pct)+' / '+percent(r.coverage_b_pct)),cell(integer(r.eligible_a-r.overlap_a)+' / '+integer(r.eligible_b-r.overlap_b)),amount(r.a_weight_with_both_outcomes_pct),difference(r.difference_pp));mb.append(tr);}if(!matched.length)empty(mb,6,s.source==='all'?'此筛选下没有可展示的预定匹配对比。':'未单独估计该来源的匹配结果。切回“合并来源”查看；匹配分层本身已精确约束来源。');
$('missing-title').textContent='后 '+s.horizon+' 个交易日的结果可用性';reasonTable('reasons-body',DATA.diagnostics['outcome_reasons_'+s.horizon]);}
function initialize(){const m=DATA.metadata;const totals=DATA.diagnostics.totals||{};$('stocks').textContent=integer(m.stocks);$('eligible').textContent=integer(totals.eligible_days);$('universe-note').textContent=m.pilot?'仅供流程核查的试运行样本':'本地目录中 '+integer(m.universe)+' 只股票的运行覆盖';$('stamp').textContent=m.finished_utc?'运行完成 '+new Date(m.finished_utc).toLocaleString('zh-CN',{hour12:false}):'运行时间未记录';
if(m.pilot||m.status!=='complete'){const notice=$('run-notice');notice.hidden=false;notice.textContent=m.pilot?'试运行预览：这里只包含少量股票，用于验证计算与页面流程，不能作为全市场研究结论。':'本次数据运行尚未标记完成，当前页面只展示已生成的统计。';}
const b=m.bootstrap||{};$('bootstrap-note').textContent='95% 描述区间：按完整市场日历进行连续 '+(b.block_days||20)+' 日区块重抽样，重复 '+(b.repetitions||500)+' 次。共同日期不足 20 天时不估计区间；日期少时结果不稳定。区间未做多重检验校正，不应把是否跨零当作已验证交易规律。';
reasonTable('exclusions-body',DATA.diagnostics.exclusions);reasonTable('quality-body',DATA.diagnostics.quality_eligible_days);
const insights=DATA.insights;if(insights&&typeof insights==='object'){$('insights-panel').hidden=false;if(typeof insights.title==='string')$('insights-title').textContent=insights.title;if(typeof insights.summary==='string')$('insights-summary').textContent=insights.summary;for(const text of Array.isArray(insights.findings)?insights.findings:[]){if(typeof text==='string')$('insights-findings').append(node('li',text));}for(const text of Array.isArray(insights.limitations)?insights.limitations:[]){if(typeof text==='string')$('insights-limitations').append(node('p','范围说明：'+text));}}
for(const id of ['threshold','scope','source','horizon','cohort'])$(id).addEventListener('change',render);render();}
initialize();
</script></body></html>'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, default=PROJECT_ROOT / "artifacts" / "analysis01" / "full")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = build_page(args.run_dir, args.output)
    print(json.dumps({"html": str(result), "bytes": result.stat().st_size}, ensure_ascii=False))


if __name__ == "__main__":
    main()
