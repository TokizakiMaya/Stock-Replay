# 分析 1 本次验证口径（运行前固定）

本文件是计算模块协作与复现约定，不能把未运行的设计当作研究结论。

## 固定参数

- 使用配置中的全部 15 分钟股票文件，所有实际记录日期；不按收益挑股票。
- 常规时间标签 09:45,10:00,10:15,10:30,10:45,11:00,11:15,11:30,13:15,13:30,13:45,14:00,14:15,14:30,14:45,15:00；09:30 竞价量单列。
- 主量比：当前量 / 此前连续 20 个市场交易日相同时段量中位数。当前日不入基准，历史缺失、零基准、来源变化不能填补。主全天分类要求当前及基准 16 槽位完整、同来源、不复权。
- 主阈值 2.0；1.5、3.0 只作预先声明敏感性检查，不从结果挑阈值。
- 早盘截至10:00（前2根）；午间首次索引6..11；尾盘首次索引14..15。
- 按股票日记录一条，五段放量掩码；场景互斥优先：early_only（早盘触发且后14根均不触发）、early_late（早盘与尾盘均触发）、early_other（早盘且后续触发但尾盘无触发）、midday_first、late_first、other_first、none。
- early_only价格状态：参考首根早盘事件。broken=10:00后任意低点 < 事件低点；未broken且D收盘>=事件收盘为held，其余faded。另保存D收盘相对事件价连续收益、D收盘在事件低点下的标志、后14根收盘>=事件收盘比例。不得把held解释为每一刻都守住事件收盘价。
- 量衰减：早盘两槽最大标准化量比为early_ratio，后14槽平均量比为later_ratio_mean；decay=后者<=前者*0.5，作为额外预固定分组（不等于无后续触发）。
- D+1/2/3/5/10收益主基准D收盘，结果均为百分数单位；只有中间各市场日所需源/完整性/价格核验有效才给出；缺失原因计数。下一日不用下一条记录代替。
- 时间验证：2023-2024探索，2025验证，2026独立延续观察（来源可能改变，单独报告）；跨期结果窗口剔除，最长10日留空，依然输出全样本descriptive统计。不事后修改定义追求显著。
- 参考市场日历由本地多只长期存在股票日K与分钟日期一致性检查形成并记录来源；推导日历限制必须披露。原价日K close/change 的参考价若与上一已知市场日收盘差>0.015，标记疑似除权/基准不一致；分钟开高低收与日K交叉核验，极值容忍0.03元但close不符>0.015的日禁用于跨日主收益。源切换和缺少日K也禁用严格跨日主结果。完整事件保留即使未来无结果。

## 模块所有权与接口

`app/analysis01/engine.py` + `tests/test_analysis01.py`：引擎代理。

```python
analyze_stock(code, history_dirs, minute_dirs, calendar, thresholds=(2.0,), baseline=20) -> {
  'rows': list[dict], 'diagnostics': dict, 'name': str
}
```

依赖numpy，Python3.9。calendar为升序ISO日期列表，目录为str列表。必须快读源JSON，不能调用逐bar Decimal慢归一。按源volume_unit归一为手。返回每个当前有完整16根的股票日（即使历史不足，eligible=False）；若输出过大可只返回eligible样本但诊断记录全部排除日数，固定选一种并告诉root。

row keys（各阈值各一条；日期/股票唯一结合threshold）：

`code,name,date,source,threshold,eligible,pattern,mask,first_time,first_ratio,first_direction,early_ratio,later_ratio_mean,later_ratio_max,late_ratio_mean,decay,price_state,event_to_close,hold_fraction,break_event_low,day_return,prior5,prior20,position20,early_volume_share,late_volume_share,trigger_count,trigger_segments,repeat5,streak,return_1,return_2,return_3,return_5,return_10,high_1,low_1,high_5,low_5,high_10,low_10,next_open_return,quality,partition`

Numeric missing=None. `first_direction` up/down/flat/none; prior5/prior20截至D-1收盘的收益，position20是D-1在此前20日高低区间位置(0..1)。repeat5近5日同pattern次数（不含当前），streak包含当前。early/late volume share以16常规棒合计为分母，竞价不包含且文档注明。source具体tick/sina。partition discovery/validation/followup。事件日缺未来不删除。

收益跨年分割边界不需要引擎抹除，统计模块按各D+k目标日期过滤，runner额外保存`target_1/2/3/5/10`或引擎提供它们。

`scripts/summarize_analysis01.py`：统计代理，读取runner输出SQLite `observations`表，字段如上。输出 `summary.csv`, `contrasts.csv`, `matched.csv`, `report.json` 与统计说明；也可直接用CLI `python scripts/summarize_analysis01.py --database ... --output ...`。主阈值2；分年份和partition、pattern与early_only price_state/decay/first_direction；bootstrap以日期连续20交易日block，种子20261224，500次；按日等权差值为主要比较区间，事件均值/中位数/正收益比例并列。重点比较early_only held vs faded/broken、early_only held vs late_first、midday_first vs late_first。匹配同股同季度同来源、prior20分箱<-5/[-5,5]/>5、放量倍数[2,3)/[3,5)/>=5、direction组（event vs event），无匹配保留并报告丢弃量，不使用未来收益择优匹配。可使用聚合分层标准化对照而非近邻单点，说明方法。

Root owns runner `scripts/run_analysis01.py`, manifests/audit/calendar, report prose/HTML, README and integration. Large outputs in `artifacts/analysis01/`；source never modified.
