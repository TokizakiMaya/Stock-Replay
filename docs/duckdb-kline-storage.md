# Stock Replay 的 DuckDB K 线存储与迁移方案

> **状态为设计提案，尚未实施。** 当前版本仍按 [网页同步说明](kline-update.md) 读取和更新 JSON。本方案中的配置、表、SQL、模块与验收项供后续开发使用。本文档不触发行情下载、数据库创建或数据迁移。

## 决策摘要

将全部股票放入一个本地文件 `local_data/market/market.duckdb`。日 K 和 15 分钟 K 各用一张表，按股票代码与日期或时间戳唯一定位。每只股票另存一行截止位置，每个有行情的股票日存一行覆盖信息。网页仍然只需点击一次更新，服务批量读位置，分别计算两个周期要补多少数据，校验后成对提交。

| 使用场景 | 设计决定 | 如何验证 |
| --- | --- | --- |
| 打开更新页 | 读股票目录与截止位置表 | 不打开历史 JSON，不扫两张 K 线表 |
| 点击更新 | 只计划未达到目标、未核验或有缺口的股票 | 已共同核验至目标的股票发起 0 次行情请求 |
| 日线和分钟线进度不同 | 独立计算拉取起点，共用一条确认边界 | 日线落后两周时，分钟线仍只按自身缺口估算 |
| 一个接口延迟 | 只提交新增的连续共同完整区间 | 不写本次下载中单边领先的尾部，仍可重试 |
| 打开图表或选股 | 按代码、日期范围及所需列查询 | 结果、排序、单位、指标预热与现有版本一致 |
| 迁移中断或切换失败 | 原始 JSON 只读留存，分批验证，按写入阶段回退 | 验证过的恢复副本可重现切换前后有效行情 |

DuckDB 主要减少本地文件解析、重复读写和全市场查询成本。搜狐与新浪的响应时间、限流和可用历史窗口仍会影响用时。需要把本地耗时和网络耗时分开记录，才能判断下一步该优化哪里。

## 目录

1. [现状与容量](#现状与容量)
2. [存储边界与访问架构](#存储边界与访问架构)
3. [七张核心表](#七张核心表)
4. [数据口径与完整性](#数据口径与完整性)
5. [一键增量同步](#一键增量同步)
6. [写入事务与故障恢复](#写入事务与故障恢复)
7. [查询与业务兼容](#查询与业务兼容)
8. [历史迁移与切换](#历史迁移与切换)
9. [备份与回滚](#备份与回滚)
10. [测试与验收](#测试与验收)
11. [实施顺序](#实施顺序)
12. [参考资料](#参考资料)

## 现状与容量

### 现有数据从哪里来

[示例配置](../config.example.json) 列出 8 段日 K、5 段 15 分钟 K 和逐笔成交目录。目录名只用于定位文件。实际起止以有效记录为准，不能用某个目录末日给全部股票设置进度。

| 当前输入 | 现有行为 | 迁移处理 |
| --- | --- | --- |
| `history_dirs` | 按配置顺序合并每日记录 | 保留分钟历史开始前的全部日线，用于指标预热 |
| `history_15m_dirs` | 按完整时间戳合并，早期含逐笔成交合成数据 | 保留来源、竞价、时点和缺失值 |
| `kline_update_dir/d` 与 `15m` | 网页新增或修正的记录，优先级最高 | 在各自历史目录之后合并，防止迁移丢掉最近更新 |
| `positions.sqlite3`、`sync_state/*.json` | 文件位置索引与核验记录 | 对照迁移结果，截止位置从有效行重建 |
| `jobs`、`transactions/pair-*` | 任务历史与成对写入恢复信息 | 先恢复未结束事务，再转换任务或只读归档 |
| `paper_db` 与 `tick_root` | 模拟交易 SQLite 和逐笔成交 ZIP | 保留原存储与读取方式 |

### 容量预算

此前本地盘点约有 5,225 只股票，日线约 37,250 个 JSON 文件、2.10 GB，15 分钟线约 25,379 个 JSON 文件、12.04 GB，合计约 14.14 GB。该数字是规划参考，实施时要用同一份冻结输入重新统计历史和更新目录。历史样本规模亦可参考 [分析 1 验证报告](analysis-01-results.md)。

按每年 240 个交易日、所有股票全程交易、每天 16 根常规分钟线估算，竞价另计。

| 对象 | 计算 | 参考行数 |
| --- | --- | ---: |
| 每个完整交易日新增日 K | 5,225 × 1 | 5,225 |
| 每个完整交易日新增常规 15 分钟 K | 5,225 × 16 | 83,600 |
| 7 年日 K | 5,225 × 240 × 7 | 8,778,000 |
| 5 年常规 15 分钟 K | 5,225 × 240 × 16 × 5 | 100,320,000 |
| 5 年有行情的股票日 | 5,225 × 240 × 5 | 6,270,000 |

覆盖表取两个周期的股票日并集。若日线覆盖 7 年、分钟线覆盖 5 年且完全包含于日线区间，覆盖表按 7 年估算。上市、退市、停牌、竞价和源数据缺口会改变实际行数。

首轮选择 100 只分层样本，分别记录原始字节数、有效行数、建表含索引后的文件大小、导入时临时空间峰值和备份体积。按不同历史长度加权外推，在全量演练后再确定磁盘预算。迁移期间须同时容纳原档、候选库、临时排序与日志、恢复副本和必要的反向导出空间。此处不预设压缩率或加速倍数。

## 存储边界与访问架构

### 目录与开关

```text
local_data/
├── market/
│   ├── market.duckdb       正式行情库
│   ├── staging/            候选库、导入清单、差异和隔离记录
│   ├── backup/             已验证的本地恢复副本及版本清单
│   └── export/             按需导出的 Parquet 或旧格式副本
├── kline_updates/          切换前使用的 JSON 覆盖层及旧任务
└── paper.sqlite3           原模拟交易账本及冻结快照
```

正式库按周期分表，全市场共享。跨年或跨春节查询用时间条件，无需拼接年度表或打开逐股数据库。Parquet 用于离线分析和交换，首版只有一套行情写入口。`local_data/` 已由 [Git 忽略规则](../.gitignore) 排除。备份另留一份在不同磁盘，避免同盘损坏。

建议以后在 [配置模块](../app/config.py) 增加下面两个字段。当前服务尚未实现这些选项。

```json
{
  "market_storage": "json",
  "market_database": "local_data/market/market.duckdb"
}
```

| 模式 | 页面读取 | 更新写入 | 用途 |
| --- | --- | --- | --- |
| `json` | 现有 JSON | 现有 JSON 更新目录 | 默认行为和切换前的回退路径 |
| `verify` | 以 JSON 结果为准，抽样比对候选库 | 只写原更新目录，按已提交的变更追平候选库 | 验证相同输入下的结果 |
| `duckdb` | 正式库 | 正式库内事务 | 完成验收后的日常运行 |

`verify` 仅比较同一输入版本。候选库还未追平的股票标记为待比对。切换后若正式库缺失、版本不符或被其他写进程占用，应明确报错并暂停写入，避免自动新建空库或悄悄切回旧 JSON。

### 进程与线程

```mermaid
flowchart TD
    UI["图表 / 选股 / 模拟练习 / 更新页"] --> API["单个 FastAPI 服务进程"]
    API --> R["查询线程各自使用独立游标"]
    API --> P["增量计划与校验"]
    P --> F["行情拉取子进程"]
    F --> S["搜狐日 K / 新浪 15 分钟"]
    F --> V["规范化与双周期检查"]
    V --> W["有界队列与单写入线程"]
    R --> DB[("market.duckdb")]
    W --> DB
    API --> A[("paper.sqlite3")]
    API --> T["逐笔 ZIP"]
```

- 服务运行一个拥有数据库读写连接的进程，部署时采用一个 Web worker。主连接由应用生命周期管理，读线程通过 `.cursor()` 获取各自的连接上下文，不跨线程共享正在执行的游标。
- 同一时刻只接受一个行情任务。更新、任务进度、元数据和修复操作统一进入写队列。拉取进程继续复用现有 HTTP 会话和接口模块，不打开正式库。
- 现有 [应用入口](../app/main.py) 为图表与选股分别构造 `Repository`。保留各自的缓存和查询上下文，共享同一数据库连接管理器。长查询采用有界分批，避免拖住前台。
- 导入、重建、恢复和版本升级使用离线独占窗口或独立候选文件。外部研究脚本使用已发布的快照或导出文件。禁止多个服务实例各自写同一原生库。
- 现有项目已在 Python 3.9.13 上验证。[DuckDB 2.0 Python 文档](https://duckdb.org/docs/2.0/clients/python/overview) 要求 Python 3.11 及以上。建议先建独立 Python 3.12 环境，固定通过测试的包版本，保留原环境用于回退。拉取子进程仍可通过 `kline_python` 指向已有环境。

## 七张核心表

以下 DDL 是第一版候选结构，供后续在隔离库验证。每个示例按出现顺序建表。行情时间使用上海本地 `DATE` 或 `TIMESTAMP`，审计时间使用 `TIMESTAMPTZ`，API 按现有中国时间格式输出。股票代码保留前导零，仅设计当前六位 A 股代码空间。

| 表名 | 粒度 | 回答的问题 |
| --- | --- | --- |
| `stocks` | 每只股票 | 哪些股票在本地，如何搜索和导航 |
| `kline_daily` | 每股每日 | 当日价格、量额、涨跌与换手 |
| `kline_15m` | 每股每个结束时刻 | 每根分钟线及其来源、竞价标识 |
| `kline_sync_state` | 每只股票 | 两个周期实际到哪里，下一次从哪里续接 |
| `kline_coverage` | 每股每个有行情的日期 | 这天缺哪一侧或哪一根分钟线 |
| `sync_jobs` | 每次任务 | 目标、范围、进度、取消和最终结果 |
| `sync_job_items` | 每次任务中的每只股票 | 请求了多少、保存了多少、失败原因与重试依据 |

### 股票目录

```sql
CREATE TABLE stocks (
    code        VARCHAR PRIMARY KEY CHECK (regexp_full_match(code, '[0-9]{6}')),
    name        VARCHAR NOT NULL,
    market      VARCHAR NOT NULL,
    industry    VARCHAR,
    list_date   DATE,
    delist_date DATE,
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    CHECK (delist_date IS NULL OR list_date IS NULL OR delist_date >= list_date)
);
```

名称缺失时沿用现有代码兜底。市场信息用于生成 `sz000001`、`sh600519` 等接口参数，无法识别或不受支持的代码保留在本地目录并给出原因。`is_active` 表示是否纳入默认更新，不能根据一次无返回自动判定退市。历史查询和按代码前后导航仍覆盖全部本地股票。

### 日 K

```sql
CREATE TABLE kline_daily (
    code         VARCHAR NOT NULL,
    trade_date   DATE NOT NULL,
    open         DECIMAL(18,4) NOT NULL,
    high         DECIMAL(18,4) NOT NULL,
    low          DECIMAL(18,4) NOT NULL,
    close        DECIMAL(18,4) NOT NULL,
    volume       BIGINT NOT NULL CHECK (volume >= 0),
    amount       DECIMAL(20,2) CHECK (amount >= 0),
    change_price DECIMAL(18,4),
    change_pct   DECIMAL(18,6),
    turnover_pct DECIMAL(18,6),
    source       VARCHAR NOT NULL,
    adjust_type  VARCHAR NOT NULL DEFAULT 'unknown',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (code, trade_date),
    CHECK (low > 0 AND low <= open AND low <= close
           AND high >= open AND high >= close)
);
```

`change_price` 对应现有日线响应中的 `change`。保留源数据中的涨跌额、涨跌幅和换手率，缺失时保留空值。涨跌幅 2.35% 存数值 `2.35`。

### 15 分钟 K

```sql
CREATE TABLE kline_15m (
    code        VARCHAR NOT NULL,
    bar_time    TIMESTAMP NOT NULL,
    open        DECIMAL(18,4) NOT NULL,
    high        DECIMAL(18,4) NOT NULL,
    low         DECIMAL(18,4) NOT NULL,
    close       DECIMAL(18,4) NOT NULL,
    volume      BIGINT NOT NULL CHECK (volume >= 0),
    amount      DECIMAL(20,2) CHECK (amount >= 0),
    is_auction  BOOLEAN NOT NULL DEFAULT FALSE,
    source      VARCHAR NOT NULL,
    adjust_type VARCHAR NOT NULL DEFAULT 'unknown',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (code, bar_time),
    CHECK (low > 0 AND low <= open AND low <= close
           AND high >= open AND high >= close)
);
```

`bar_time` 保留完整源时间戳，常规线用结束时刻。日期由上海本地时间直接取日。保留原始竞价标记和时间。分钟涨跌按当前读取器的前一根有效收盘价计算，区间查询额外读取前一根再裁掉。首次无前值时返回空。

两张行情表的每个业务键只保存一条当前有效记录。`source` 和 `adjust_type` 描述该记录的来源和口径。若将来同时保存原价、前复权和后复权，需要先扩展主键、覆盖表、进度和缓存键。第一版遇到已知且不兼容的复权口径，先隔离冲突。

### 股票截止位置

```sql
CREATE TABLE kline_sync_state (
    code                 VARCHAR PRIMARY KEY,
    daily_latest         DATE,
    minute_latest        TIMESTAMP,
    minute_complete_date DATE,
    synced_through       DATE,
    checked_through      DATE,
    checked_version      BIGINT,
    last_sync_at         TIMESTAMPTZ,
    last_success_at      TIMESTAMPTZ,
    sync_status          VARCHAR NOT NULL DEFAULT 'pending',
    last_error           VARCHAR,
    data_version         BIGINT NOT NULL DEFAULT 0 CHECK (data_version >= 0),
    CHECK (synced_through IS NULL OR
           (daily_latest IS NOT NULL AND minute_complete_date IS NOT NULL
            AND synced_through <= daily_latest
            AND synced_through <= minute_complete_date)),
    CHECK (minute_complete_date IS NULL OR
           (minute_latest IS NOT NULL AND minute_complete_date <= CAST(minute_latest AS DATE))),
    CHECK ((checked_through IS NULL) = (checked_version IS NULL))
);
```

| 字段 | 定义与用途 |
| --- | --- |
| `daily_latest` | 本股日线实际最大日期，即使分钟线落后也如实记录 |
| `minute_latest` | 本股分钟线实际最大时间，允许截止于盘中 |
| `minute_complete_date` | 16 个常规时点都存在的最近日期，不要求同日日线已到 |
| `synced_through` | 已确认的双周期共同完整日，增量检查不能跨过续接区间内的已知缺口 |
| `checked_through` | 上次完整核验的请求上界，可能遇到双边均无数据的休市日 |
| `checked_version` | 上次完整核验对应的行情版本，随核验目标同时设置或清空 |
| `data_version` | 每股内容版本，每次实质性写入最多加一，重复检查、日志和重试不加一 |
| `last_sync_at`、`last_success_at` | 最近尝试与最近成功核验时间，失败只更新前者 |
| `sync_status`、`last_error` | `pending`、`updated`、`empty`、`partial`、`failed` 及原因 |

例如日 K 已到周二，分钟 K 到周二 14:45，最后完整分钟日及共同截止仍为周一。此时直接取两个最新日期的较小值会误报周二已同步。另一个例子是节假日目标为周二，两端实际都只到周一，即使核验目标记录为周二，下次点击也要重查。

### 每日覆盖

```sql
CREATE TABLE kline_coverage (
    code         VARCHAR NOT NULL,
    trade_date   DATE NOT NULL,
    has_daily    BOOLEAN NOT NULL,
    minute_count USMALLINT NOT NULL,
    minute_mask  USMALLINT NOT NULL,
    has_auction  BOOLEAN NOT NULL,
    is_complete  BOOLEAN NOT NULL,
    PRIMARY KEY (code, trade_date),
    CHECK (is_complete = (has_daily AND minute_mask = 65535)),
    CHECK (has_daily OR minute_count > 0)
);
```

`minute_count` 统计该股当天全部独立分钟时间戳，含竞价。`minute_mask` 只记录 16 个标准时点。`has_auction` 表示当天是否有确认的竞价记录。覆盖表由两张行情表派生，可重建。更新时仅重算受影响的股票日，某天两边均无有效行时不产生覆盖行。

### 同步任务

```sql
CREATE TABLE sync_jobs (
    id              VARCHAR PRIMARY KEY,
    retry_of        VARCHAR,
    mode            VARCHAR NOT NULL,
    period          VARCHAR NOT NULL CHECK (period IN ('both', 'd', '15m')),
    scope           VARCHAR NOT NULL CHECK (scope IN ('all', 'selected')),
    start_date      DATE,
    target_date     DATE NOT NULL,
    status          VARCHAR NOT NULL,
    total           INTEGER NOT NULL CHECK (total >= 0),
    processed       INTEGER NOT NULL DEFAULT 0,
    succeeded       INTEGER NOT NULL DEFAULT 0,
    empty           INTEGER NOT NULL DEFAULT 0,
    skipped         INTEGER NOT NULL DEFAULT 0,
    failed          INTEGER NOT NULL DEFAULT 0,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    current_code    VARCHAR,
    current_period  VARCHAR,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    started_at      TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    message         VARCHAR,
    CHECK (processed = succeeded + empty + failed AND processed <= total),
    CHECK (skipped BETWEEN 0 AND empty)
);
```

`skipped` 是 `empty` 中完全跳过网络的数量，不能重复加到 `processed`。`partial_sync` 的股票仍计入 `failed`，兼容现有页面。任务状态沿用 `queued`、`running`、`cancelling`、`completed`、`partial`、`failed`、`cancelled` 和 `interrupted`。

### 逐股任务结果

```sql
CREATE TABLE sync_job_items (
    job_id                VARCHAR NOT NULL,
    code                  VARCHAR NOT NULL,
    status                VARCHAR NOT NULL DEFAULT 'queued',
    planned_version       BIGINT,
    daily_start           DATE,
    minute_start          DATE,
    initial_requested_bars INTEGER,
    requested_bars        INTEGER,
    request_count         INTEGER NOT NULL DEFAULT 0,
    returned_bars         INTEGER,
    available_start       TIMESTAMP,
    available_end         TIMESTAMP,
    daily_rows            INTEGER NOT NULL DEFAULT 0,
    minute_rows           INTEGER NOT NULL DEFAULT 0,
    changed_daily         INTEGER NOT NULL DEFAULT 0,
    changed_minute        INTEGER NOT NULL DEFAULT 0,
    daily_latest          DATE,
    minute_latest         TIMESTAMP,
    synced_through        DATE,
    skipped               BOOLEAN NOT NULL DEFAULT FALSE,
    partial_sync          BOOLEAN NOT NULL DEFAULT FALSE,
    committed             BOOLEAN NOT NULL DEFAULT FALSE,
    error_code            VARCHAR,
    error_message         VARCHAR,
    message               VARCHAR,
    started_at            TIMESTAMPTZ,
    finished_at           TIMESTAMPTZ,
    duration_ms           BIGINT,
    PRIMARY KEY (job_id, code)
);
```

创建任务时将去重后的股票范围固化为明细。`daily_start` 或 `minute_start` 为空表示无需请求对应周期。`requested_bars` 和 `returned_bars` 记录新浪最终一次窗口的请求量与原始返回量，`request_count` 统计窗口请求次数。`daily_rows`、`minute_rows` 统计按日期筛选并参与校验的行数，含重叠核验。`changed_*` 单独统计实际新增和修正，`committed` 表示本次有行情变更提交。

逐股保存完成时的三个截止位置，历史任务不随下一次更新变化。重试新建任务并关联 `retry_of`。保留兼容 API 所需的日志、覆盖诊断和逐次请求明细，可用按任务编号组织的本地日志文件。日志缺失不得影响重试判定。任务汇总以明细为准，恢复时可重新聚合。

### 约束与物理布局

1. 写入器先校验股票、任务和明细的引用关系。批次验收用反连接检查孤立记录。核心表以主键及行内约束作为最后一道检查。
2. 初次导入按 `(code, trade_date)` 和 `(code, bar_time)` 排序，尽量让单股连续历史物理相邻，便于 DuckDB 利用分区统计信息跳过无关数据块。查询结果仍显式排序。
3. 主键会增加索引空间和维护成本。先测亿级分钟表复合主键的内存、导入速度及增量写入成本。避免对同一列重复建索引，先用 `EXPLAIN ANALYZE` 验证执行计划。
4. 若持续追加导致查询变慢，评估离线排序重建，验收后切换文件。首版不安排每晚重建。库标识、结构版本、迁移清单与签名映射作为运维元数据独立维护，随备份一起保存。

## 数据口径与完整性

### 只换算一次

以 [现有数据读取器](../app/data.py) 和 [下载校验](../app/kline_update.py) 的输出作为兼容基准。存储统一使用股、元、百分数值，面向页面的成交量仍为手。导入器必须明确输入是原始记录还是已经换算为手的应用对象。

| 原字段或来源 | 入库规则 | 兼容输出 |
| --- | --- | --- |
| 搜狐日 K 的 `volume` | 手 × 100，存整数股 | 除以 100 返回手，可有小数 |
| 日 K 的 `amount_wan` | 万元 × 10,000，存元 | 返回元，已有 `amount` 且没有 `amount_wan` 时原值按元读 |
| 15 分钟 `volume_unit=share` | 原值存股 | 除以 100 返回手 |
| 15 分钟 `volume_unit=hand` | 手 × 100，存股 | 除以 100 返回手 |
| 15 分钟 `amount_unit=yuan` | 有效值直接存元，缺失保持 `NULL` | 页面留空，不以收盘价乘成交量补造 |
| `change_pct`、`turnover_pct` | 解析为百分点数值 | 保持当前百分比展示 |
| `source`、`adjust` | 逐行来源优先，再取文件级说明，无法证明时记 `unknown` | 保留现有来源标签与价格口径提醒 |

例如日线 12,345 手、123.45 万元，库中分别为 1,234,500 股、1,234,500.00 元。新浪分钟线 12,345 股、成交额缺失，库中为 12,345 股和 `NULL`，图表显示 123.45 手。

- 历史说明中，2025-09-29 之后的分钟线主要来自新浪，更早的数据由逐笔成交合成。将已确认的来源分别映射为 `sina`、`tick_aggregate`，日线已确认的搜狐来源用 `sohu`。保留原标签及映射表以便兼容历史分析。分界日期只作抽查线索，不能单凭日期改写某行来源。
- 原价明确时使用 `none`。未知复权口径保留 `unknown`，不自动复权。若同一股票跨来源口径不明，沿用现有风险提示，不把两种口径强行解释为同一种。
- 从源数字文本按十进制解析，转换前检查有效位、整数股、范围和溢出。候选精度需要用样本及全量扫描验证。若有效记录会因价格 4 位、金额 2 位或百分数 6 位限制而丢失精度，先报告字段和样例，扩展类型再导入。禁止静默四舍五入或截断。
- 股票代码、周期、日期与时间必须匹配。拒绝非有限数、非正价格、开收超出高低区间、负成交量和未知单位。历史可选字段按旧读取器规则转空时记录原因。在线更新遇到非法源记录整股拒绝，不能把解析异常当作无新增。

### 16 个常规时点

与 [现有位置索引](../app/kline_positions.py) 的 `STANDARD_TIMES` 保持相同顺序，从最低位开始编号。秒数均为 00。

| 位序 | 0 / 8 | 1 / 9 | 2 / 10 | 3 / 11 | 4 / 12 | 5 / 13 | 6 / 14 | 7 / 15 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 上午 0–7 | 09:45 | 10:00 | 10:15 | 10:30 | 10:45 | 11:00 | 11:15 | 11:30 |
| 下午 8–15 | 13:15 | 13:30 | 13:45 | 14:00 | 14:15 | 14:30 | 14:45 | 15:00 |

```text
minute_mask        = 每个已出现的标准时点对应的 1 << 位序，逐项按位或
minute_complete    = minute_mask == 65535
is_complete        = has_daily AND minute_complete
missing_mask       = 65535 XOR minute_mask
```

09:25 或 09:30 的竞价线保留源时间，不相互改标，不占常规位。其他被旧读取器接受的非标准时点保留并记录诊断。16 根常规线加 1 根竞价线可以完整。15 根常规线加 1 根竞价线即使也是 16 行，仍缺一根。重复时间戳也不能填补其他时点。

### 历史完整度与本次续接分开判断

迁移对全历史建覆盖记录，同时记录每只股票两种周期开始重叠的日期、最早已知缺口和来源说明。日线独有的早期历史正常保存。首次基线用最近的有效共同完整日，未核验前 `checked_through` 和 `checked_version` 保持空值。历史内部缺口进入单独的审计报告，不能以末日完整宣称全部历史无缺口。

一键更新校验从上次确认边界到目标的续接区间，并纳入两个周期各自的重叠起点与该范围内已知的缺口。该区间内任一侧出现过行情的日期都要核验两侧。双方都没有记录的日期无法仅靠行情区分休市、停牌和共同漏数。首版不造 K 线，不把每个工作日强制当作交易日。可在后续接入可靠交易日历与停复牌信息后增加独立的历史审计。

## 一键增量同步

### 按钮和 API

默认入口仍为 `/update`。用户点击“一键同步全部本地股票”，也可指定六位代码。后端负责确定日期、两个周期和拉取数量。打开页面、查询进度和刷新状态均不下载行情。

| 现有路径 | DuckDB 模式下的处理 |
| --- | --- |
| `GET /api/kline-update/config` | 返回接口依赖、目标日期、股票范围和位置概览 |
| `GET /api/kline-update/positions` | 批量读目录及已提交的位置，不逐股核验 JSON 路径 |
| `POST /api/kline-update/sync` | 固化目标和范围，创建一个双周期任务 |
| `GET /api/kline-update/jobs` 与 `GET /api/kline-update/jobs/{id}` | 最近任务摘要、明细、覆盖说明与日志 |
| `POST /api/kline-update/jobs/{id}/cancel` | 设置停止请求，保留已提交的股票 |
| `POST /api/kline-update/jobs/{id}/retry` | 根据失败、部分完成和未处理明细重新规划 |
| `POST /api/kline-update/jobs` | 兼容旧的单周期手工更新，变更后重新计算覆盖并撤销受影响的双周期核验 |

默认请求体为 `{"scope":"all","codes":[]}`。指定股票示例为 `{"scope":"selected","codes":["000001","600519"]}`。保持同源检查、参数校验、并发任务拒绝和刷新后续查行为。现有字段与进度计数见 [网页同步 API](kline-update.md#api)。

### 第一步，定目标并跳过已完成的股票

按上海时间在创建任务时确定上界 `target`。周一至周五 15:30 之前取上一工作日，15:30 起取当天。周末回退至最近的周五。一次任务中保持目标固定，即使任务跨过 15:30 或午夜。

一次查询取目标股票列表及对应 `kline_sync_state`。只有以下条件同时满足才直接标记为 `empty`、`skipped=true`，不调用任何行情接口。

1. `synced_through >= target`，并且 `checked_through >= target`。
2. `checked_version = data_version`，属于同一数据库实例和当前覆盖规则。
3. 不存在待处理的续接缺口、未完成的单周期修复或需要重验的异常状态。

两端都迟到时，可能 `checked_through = target` 而 `synced_through < target`，仍需重新请求。当天已有记录但未经核验时保留末日重叠请求，防止把盘中记录直接标为收盘。

### 第二步，分别规划起点

| 条件 | 日 K | 15 分钟 K |
| --- | --- | --- |
| 通常情况 | 从 `daily_latest` 当日开始 | 从 `DATE(minute_latest)` 当日开始 |
| 缺少末值 | 取 `target - 30 个自然日` | 优先用 `minute_complete_date`，再回退 30 个自然日 |
| 续接区间已有缺口 | 向前移到最早缺日线的日期 | 向前移到最早缺标准时点的日期 |
| 目标早于实际今天，且本侧本地覆盖已完整 | 可跳过本侧请求 | 可跳过本侧请求 |

两侧起点均不晚于目标，包含末日用于核对修订。只按最早需要检查的日期查 `kline_coverage`，不以落后的一侧强制扩大另一侧的正常请求范围。某周期无历史时，30 天用于建立近期增量基线，早年历史另走离线导入。两侧都没有可确认记录时，不能创建虚假的共同截止日期。

### 第三步，按接口能力计算拉取量

**搜狐日线**使用现有 `stock_tool/api/sohu_api.py`，直接传日线起点与目标日，包含两端。仍由现有拉取模块处理复用连接、限流和失败重试。

**新浪 15 分钟线**使用 `stock_tool/fetch_kline_15m_sina.py` 中的 `fetch_bars`，沿用 [当前接口适配器](../app/kline_provider.py) 的滚动窗口。请求地址和参数如下。

```text
https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData
symbol=sz000001 或 sh600519
scale=15
ma=no
datalen=按下式计算
```

```text
today       = 实际发起请求时的上海日期
weekdays    = [minute_start, today] 内周一至周五的天数，含首尾
initial     = min(8000, max(32, weekdays * 17 + 17))
```

新浪只支持从最新记录向前取 N 根。即使目标是更早的工作日，也要用真实今天推算窗口，否则最新行情会挤掉起点附近的记录。每个工作日按 16 根常规线加 1 根可能的竞价线估算，再加 17 根边界余量。节假日带来的多取部分在本地过滤。

1. 校验完整响应，记录原始首末时间、条数及请求次数。先判覆盖，再按日期过滤。
2. 若最早记录已不晚于起点当天 09:45，可停止扩窗。若返回量少于请求量或为空，也停止扩窗，转入本地完整性判断。
3. 若返回量已满且最早仍晚于起点当天 09:45，将 `datalen` 翻倍。总计最多请求 3 次，单次上限 8,000 根。仍无法覆盖时报告窗口不足。
4. 过滤出 `[minute_start, target]` 内记录，和已有分钟记录共同校验。禁止把 8,000 当成固定拉取量或日期翻页能力。超出窗口的历史缺口另行导入已保留的行情或经验证的逐笔合成结果。

### 算例

假设上海当前日期为 2026-12-29，已过 15:30，日线截至 12 月 15 日，分钟线完整至 12 月 23 日。期间假设每个工作日正常交易，无额外缺口、竞价或修订。

| 项目 | 计算结果 |
| --- | --- |
| 搜狐请求 | 12 月 15 日至 29 日，含重叠日共 11 个工作日 |
| 新浪窗口 | 12 月 23、24、25、28、29 日，共 5 个工作日，首次 `5 × 17 + 17 = 102` 根 |
| 分钟筛选 | 5 × 16 = 80 根参与校验，其中 16 根为末日重叠 |
| 实际新增 | 日线 10 根，分钟线 64 根，重复的旧记录不改版本 |
| 再次点击 | 若双周期已核验至 29 日，版本未变且无待修复缺口，两个接口均跳过 |

此例说明请求量、筛选量与新增量的区别。实际条数依接口返回和本地已有记录而定。

### 第四步，判定能提交到哪一天

把本地覆盖和本次两侧有效行按键合并成候选覆盖，再按日期检查。旧数据在本轮下载区间外继续保留。只有本次新增的共同完整区间能推进确认位置。

| 候选结果 | 行情处理 | 进度与下次操作 |
| --- | --- | --- |
| 两边完整到目标 | 合并有变化的行 | `updated` 或 `empty`，记录核验目标及提交后版本 |
| 两边实际同日结束，但都早于目标 | 可确认实际完整日，保留实际截止 | 若无新增计 `empty`，下次点击仍检查 |
| 日线只到 28 日，分钟到 29 日，新增完整区间到 28 日 | 两侧本次输入均裁到 28 日 | `failed`、`partial_sync=true`，已提交则 `committed=true`，保留待续接 |
| 首个缺口后又出现完整日 | 属于区间内部缺口，整股不写 | 写明缺口日期、缺少的时点与窗口信息 |
| 只有单边新尾部，缺口前无可推进的完整日 | 不提交本次行情 | 记录待续接原因，重试时重新计算 |
| 请求失败、数据非法或补不齐内部缺口 | 回滚或放弃该股本轮变更 | 保留原行情和已确认位置，不推进核验目标 |
| 两边完全没有可确认的共同记录 | 保留本地数据 | 报告无法确认，不以今天填充进度 |

部分成功时不得删除原库中已经存在的单边领先记录。裁剪仅影响本次准备写入的候选行。失败与部分成功不写新的成功核验目标，下一轮仍可重试。

## 写入事务与故障恢复

### 从拉取到提交

```mermaid
sequenceDiagram
    participant UI as 更新页
    participant J as 任务服务
    participant F as 拉取进程
    participant W as 写入线程
    participant D as DuckDB
    UI->>J: 点击一键更新
    J->>W: 登记任务及去重股票范围
    W->>D: 持久化任务和明细
    J->>D: 批量读取位置、版本和必要覆盖
    loop 每只待处理股票
        J->>F: 只请求需要的周期与范围
        F-->>J: 记录与覆盖诊断
        J->>J: 校验、去重、确定共同前缀
        J->>W: 候选数据与规划时版本
        W->>D: 事务内核对版本并合并双周期
        W->>D: 重算覆盖、位置、任务结果并提交
        W-->>J: 提交成功后通知缓存失效
    end
    UI->>J: 轮询任务和位置
    J-->>UI: 返回已提交的结果
```

1. **事务外准备。** 拉取、重试、等待限流、解析和校验在数据库写事务之外完成。对同一响应里完全相同的重复键去重，遇到同键不同值直接报告上游冲突。历史导入的目录优先级另行处理。
2. **有界入队。** 将通过校验的行批量装入当前写连接的临时表。先用逐股事务建立正确性基线，再对比每批 20–50 只和按时间触发的小批提交。设置行数与内存上限，队列满时暂停生产，避免积压全市场响应。
3. **复核版本。** 开始事务后重读当前股票的 `data_version` 与任务状态。若与 `planned_version` 不同，丢弃旧计划并重新核验。首次写入不存在状态行时先初始化，版本从 0 起。
4. **确定差异。** 用业务键匹配目标，按实际业务列比较，排除请求时间、日志、`updated_at`。提交前按股票和周期分别计数新增、修正与未变行，收集受影响的股票日。
5. **原子提交。** 合并两个周期的差异，重算受影响的覆盖行和实际截止，按共同完整区间更新确认状态。任一侧内容变化只使本股 `data_version` 加一。成功核验写入提交后的版本。任务明细与汇总在同一事务落库。
6. **提交后发布。** 失效本次变更股票的图表、选股和位置缓存。未变行不刷新时间戳。只更新核验时间或任务结果时行情版本保持不变。

### 合并 SQL 示例

以下示例展示分钟表的空值安全比较。`stage_15m` 已经去重、按共同截止裁剪并和目标表使用相同的业务字段类型。应在上述同一个显式事务内执行。实际实现可先物化差异表并复用它统计计数，避免重复计算。

```sql
MERGE INTO kline_15m AS t
USING stage_15m AS s
ON t.code = s.code AND t.bar_time = s.bar_time
WHEN MATCHED AND (
       t.open        IS DISTINCT FROM s.open
    OR t.high        IS DISTINCT FROM s.high
    OR t.low         IS DISTINCT FROM s.low
    OR t.close       IS DISTINCT FROM s.close
    OR t.volume      IS DISTINCT FROM s.volume
    OR t.amount      IS DISTINCT FROM s.amount
    OR t.is_auction  IS DISTINCT FROM s.is_auction
    OR t.source      IS DISTINCT FROM s.source
    OR t.adjust_type IS DISTINCT FROM s.adjust_type
) THEN UPDATE SET
    open = s.open, high = s.high, low = s.low, close = s.close,
    volume = s.volume, amount = s.amount, is_auction = s.is_auction,
    source = s.source, adjust_type = s.adjust_type, updated_at = now()
WHEN NOT MATCHED THEN INSERT
    (code, bar_time, open, high, low, close, volume, amount,
     is_auction, source, adjust_type)
VALUES
    (s.code, s.bar_time, s.open, s.high, s.low, s.close, s.volume, s.amount,
     s.is_auction, s.source, s.adjust_type);
```

日线改用 `(code, trade_date)`，比较列去掉 `is_auction`，加入 `change_price`、`change_pct` 和 `turnover_pct`。两侧都不按“本次未返回”删除历史。相同数据重复执行应产生 0 条行情变更，`NULL` 与 `NULL` 比较也应视为相同。

### 异常处理

| 故障点 | 要求 |
| --- | --- |
| 调用接口超时或源数据异常 | 不进入行情写事务，通过写队列单独记录失败和耗时 |
| 日线已合并，分钟合并失败 | 回滚整个事务，恢复提交前的两张表、覆盖、位置与版本 |
| 小批次中一股约束错误 | 批次先整体回滚，再拆分定位，最后逐股重试并隔离坏数据 |
| 磁盘不足、库损坏或持续写入错误 | 停止接收新任务，保留最后一次可验证的提交，不循环重试整批 |
| 提交成功后进程退出，网页未收到响应 | 按任务和股票主键查询已提交结果，禁止重复累计进度 |
| 用户取消 | 停止发起新请求，在事务边界停止，已提交股票保留，未处理股票可重试 |
| 服务异常退出 | 由引擎恢复已提交数据，服务将遗留活动任务标记为 `interrupted`，从明细重算统计 |

明细只有从未完成状态进入终态时才能增加一次计数。行情事务回滚后，若数据库仍可写，用新的短事务记录失败。若错误导致数据库不可写，先写本地故障日志，恢复后以库中已提交的明细为依据。写线程和进程重启都不能通过删除日志文件来“解锁”。

## 查询与业务兼容

### 更新页概览

下面的查询只读取股票目录和位置表。目录范围应与任务支持的股票范围一致。通过左连接保留尚无状态行的股票，避免未导入或未核验的股票从分母消失。

```sql
SELECT
    count(*) AS total,
    count(p.code) AS indexed,
    min(p.daily_latest) AS daily_min,
    max(p.daily_latest) AS daily_max,
    min(p.minute_latest) AS minute_min,
    max(p.minute_latest) AS minute_max,
    min(p.synced_through) AS synced_min,
    max(p.synced_through) AS synced_max,
    count(*) FILTER (WHERE p.synced_through IS NULL
        OR p.daily_latest IS DISTINCT FROM p.minute_complete_date) AS unsynced
FROM stocks AS s
LEFT JOIN kline_sync_state AS p ON p.code = s.code
WHERE s.is_active;
```

保持现有 `unsynced` 的位置统计口径。`indexed` 只统计完成位置构建后发布的状态行。若需展示“已核验至本次目标”的数量，应按跳过条件另算 `verified_to_target`。双周期末日相同仍可能落后于今天。重建中明确返回部分覆盖和进度，沿用现有 `positions` 与 `indexing` 响应结构。

### 单股区间与指标预热

SQL 参数由驱动绑定。内部查询统一左闭右开。若页面按自然日传入含结束日的范围，服务把右界换成次日零点。分钟过滤直接比较时间戳，避免在过滤列上逐行取日期。

```sql
SELECT trade_date, open, high, low, close, volume, amount,
       change_price, change_pct, turnover_pct, source, adjust_type
FROM kline_daily
WHERE code = ? AND trade_date >= ? AND trade_date < ?
ORDER BY trade_date;

SELECT bar_time, open, high, low, close, volume, amount,
       is_auction, source, adjust_type
FROM kline_15m
WHERE code = ? AND bar_time >= ? AND bar_time < ?
ORDER BY bar_time;
```

[指标模块](../app/indicators.py) 先保持现有实现。MA 按有效记录向前补足窗口。MACD、TRIX 等递推指标先使用与原逻辑相同的完整历史前缀，计算后裁剪显示区间。仅取可见窗口再计算会改变首屏指标。缓存可按 `(库标识, code, period, data_version, 范围, 指标参数)` 定位。

### 日截面与批量选股

单日涨幅排序只读日线。增加代码作为第二排序键，保证相同涨幅时分页与回归测试稳定。

```sql
SELECT d.code, s.name, d.close, d.change_pct, d.amount
FROM kline_daily AS d
JOIN stocks AS s ON s.code = d.code
WHERE d.trade_date = ? AND d.change_pct IS NOT NULL
ORDER BY d.change_pct DESC, d.code
LIMIT 50;
```

批量选股将本轮代码装入当前查询连接的临时表 `selected_codes(code)`，每个代码仅出现一次。查询按股票和日期有序流式返回，控制一次加载的股票批量。

```sql
SELECT d.code, d.trade_date, d.open, d.high, d.low, d.close, d.volume
FROM kline_daily AS d
JOIN selected_codes AS s ON s.code = d.code
WHERE d.trade_date <= ?
ORDER BY d.code, d.trade_date;
```

保持 [选股模块](../app/screener.py) 的 `_daily_prefix` 截止逻辑，截止之后的行情不得参与预热、信号、排序或异常判断。一次筛选应使用一致的读快照，避免不同批次横跨两次行情版本。长任务如影响交互查询，可改用标记过版本的离线快照。

### 模拟交易与旧账户

[模拟交易](../app/paper.py) 当前用源路径、文件大小和修改时间判断数据变化，并把练习所需行情冻结在 SQLite 中。直接改成数据库文件大小或修改时间会导致任意股票更新都影响其他账户。

1. 切换前按股票保存旧签名、对应的有效行情摘要、候选库标识及基线 `data_version`。只有新旧有效内容一致时才建立映射。
2. 新建练习在一个 DuckDB 只读事务中取得两种周期和版本，按现有格式冻结行情，再写入 SQLite。持久化后复核本股版本，发现并发变更按既有冲突规则处理。两个数据库各自拥有事务边界。
3. 新签名使用 `(库标识, code, data_version)`。数据库恢复、替换或重建要区分版本世代，避免新旧库恰好出现相同版本号时误判。
4. 旧签名命中已验证映射且本股仍在基线版本时，允许沿用。缺少映射时用账户冻结的相关历史逐项对照，无法证实一致或行情已改变时继续冻结。已冻结账户不得因切换获得新的交易权限。
5. 更新其他股票、重复核验或重启服务不得冻结该股练习。真实变更后仍可查看旧快照，继续练习按 [现有模拟交易规则](paper-trading.md) 办理。

旧研究结果继续引用原数据清单。若研究程序将来改为读 DuckDB，必须生成新的输入快照、来源映射和版本记录，分别核对结果，避免复用旧分析的缓存。

## 历史迁移与切换

### 阶段 A，制作可重复的输入清单

1. 记录仓库提交、配置路径、历史目录顺序、更新目录、读取器版本和依赖版本。列出每个输入文件的股票、周期、路径、大小、修改时间及内容摘要。清单输出到本地迁移目录，不提交行情或账户信息。
2. 暂停新的更新任务，等正在执行的任务结束，按 [原成对事务恢复逻辑](../app/kline_sync.py) 处理 `transactions/pair-*`。恢复不了的股票先报告，禁止绕过事务直接读两份可能不同步的文件。
3. 保存只读基线，包含历史来源清单、更新层、任务历史、签名与模拟账户一致性备份。若初次导入期间继续允许旧系统更新，必须固定导入所用快照，并跟踪之后的提交。
4. 运行只读预检，按周期和来源统计最早、最晚、有效行、异常行、重键冲突、成交量单位、金额空值、精度分布和非标准时点。先确认候选字段能无损容纳有效数据。

### 阶段 B，分批导入候选库

读取顺序与现有应用一致。日线由 `history_dirs` 依次合并，再叠加 `kline_update_dir/d`。分钟线由 `history_15m_dirs` 依次合并，再叠加 `kline_update_dir/15m`。同一合法业务键采用后配置来源最后一条有效记录。相同记录折叠，冲突保留新旧来源、键、差异列与胜出原因。无效记录不能覆盖先前的有效值。

```text
按股票代码稳定排序
  读取该股原始文件与更新层，复核清单并规范化字段
  逐周期按业务键合并，输出冲突和异常明细
  与旧读取器的有效结果比较
  在候选库事务内写入两张行情表
  从有效记录生成覆盖、截止位置和基线版本
  提交完成后记录本批清单、计数与校验摘要
  清理该批临时数据，继续下一批
```

- 分批读取和批量写入，不将全部分钟历史加载进一个 Python 列表。先跑 100 只分层样本，再扩到全量。
- 清单至少包含 `run_id`、股票、输入摘要、转换版本、状态、有效行数、异常数、首末时间和输出摘要。断点续跑只跳过输入及规则未变、输出也已核验的批次。库已提交而外部清单尚未更新时，先核对库内结果再续跑。
- 候选库中若某股票的输入被替换或移除了旧行，重新构建该股票完整分区并核对行集，防止只做增量合并而残留旧键。正式库日常更新仍按增量规则执行。
- 对比 `positions.sqlite3` 和 `sync_state`。若旧签名、有效行或核验规则不匹配，保留重建的实际截止并清空核验标记。可证明等价的旧核验记录才能绑定新版本。
- 转换可恢复的历史任务，保留原编号及重试关联。无法完整映射的旧日志只读归档，记录可检索路径。任何旧活动任务均需与旧服务核对，不自动发起网络重试。

### 阶段 C，影子读取

`verify` 模式下由原路径提供页面结果，候选库只读对照。对每次更新，记录原系统提交后的受影响代码与版本，按股重新导入变化内容后再进行同版本比较。另用清单差异发现服务外修改、删除和覆盖文件变动，防止只靠内存事件漏掉变更。

| 对比维度 | 必须检查的内容 |
| --- | --- |
| 股票目录 | 代码集合、前导零、名称、搜索、前后导航和支持范围 |
| 行情 | 有效主键全集、价格、量额、空值、涨跌、来源、复权与竞价 |
| 覆盖 | 每日掩码、单边日期、最近完整分钟日、共同截止及未核验原因 |
| 业务 | 图表边界、指标、选股信号、回放顺序、练习冻结状态 |
| 更新计划 | 同一基线和目标下的日线起点、分钟起点、初始请求根数与跳过条件 |

差异报告保存到 `staging/`，包括代码、日期或时刻、字段、旧值、新值和归因。禁止以“总行数相同”替代逐键对账。与旧系统相比故意修复的错误必须单独列明，经过确认后才能计为已解释差异。

### 阶段 D，最终切换

1. 短暂停止写入，等待队列排空，复核未提交事务和输入清单。记录最后一次 JSON 提交位置与切换批次。
2. 追平从冻结快照开始变动的股票，重跑差异检查。完整保留旧更新目录，制作正式切换前的候选库恢复副本。
3. 关闭候选库连接，确认没有其他进程占用。发布已验证的库与相匹配的元数据，切换 `market_storage`。先开放只读访问，检查页面、位置、选股和旧账户。
4. 在隔离副本用固定的合成响应验证更新、重试、回滚与反向导出。通过验收后再开放正式写入口。实际行情更新仍由用户点击触发。
5. 记录切换时刻、库标识、应用和依赖版本、旧目录清单、备份位置及回退负责人。保留旧环境与只读原档，直至恢复演练和观察期结束。

## 备份与回滚

### 备份边界

- 全量导入完成、正式切换前、引擎或结构升级前各制作一份恢复点。正式运行后按可接受的数据损失窗口安排周期备份，记录最近可恢复任务和每股版本。
- 首版采用停写、排空事务、执行 `CHECKPOINT`、正常关闭全部连接后复制数据库文件及配套元数据的方式。不能在活跃写入时只复制主文件，也不能手工删除尚未恢复的 WAL。
- 同时保留配置、结构版本、导入清单、签名映射、任务日志和依赖锁定信息。模拟账本按 SQLite 一致性备份方式单独保护。备份清单分别注明行情和账本对应的时间点。
- 在独立目录打开恢复副本，校验表结构、行数、内容摘要、位置和代表性图表。只有通过还原检查的备份才标记为可用。Parquet 可用于交换和复算，单独导出 K 线无法恢复任务、约束与核验状态。

### 按写入阶段回退

| 阶段 | 回退动作 | 恢复写入前的条件 |
| --- | --- | --- |
| 候选库导入或影子验证期间 | 停止候选库任务，继续 `json` 模式 | 原系统事务链和覆盖层正常 |
| 已切到 DuckDB，尚无独有行情变更 | 停止服务，切回旧配置和原环境 | 旧行情与切换基线一致，保留切换后任务及新账户的兼容信息 |
| DuckDB 已接收独有行情变更 | 先停写备份，将变更反向导出到新的 JSON 更新目录 | 旧读取器逐键比对通过，确认能继续增量更新 |
| 库损坏或升级不兼容 | 使用匹配版本在隔离路径恢复最近可验证副本 | 标明恢复截止与可能丢失的区间，未核对前不得覆盖现场 |

### 已有新写入后的反向导出

1. 使用切换基线和现库有效行比较，定位所有变更股票及键，包含旧日期修订。不能只按 `trade_date > 切换日期` 筛选。
2. 以切换时的旧更新层为基础创建新的恢复目录，保留未变股票、旧覆盖记录和任务归档。将本次差异按业务键合并到恢复目录。原历史与原更新层不动。
3. 日 K 输出旧接口要求的 `day=YYYYMMDD`、手和万元，分钟输出完整 `time`、股和元。保持旧写入器要求的 `source`、`adjust`、`period`、单位、排序及空值语义。若变更无法以旧格式无损表达，暂停切回并保留 DuckDB 快照。
4. 使用旧位置索引逻辑重建 `positions.sqlite3`。旧签名不再有效时清空对应的核验标记，重新核对 `sync_state`。任务历史按版本留档，不能让已结束任务重新运行。
5. 对比恢复目录与正式库全部变更股票的有效行、覆盖和实际截止，核对旧练习及切换后新练习的签名兼容性。保留当前账本，不用切换前的旧账本覆盖之后的交易。
6. 通过验证后才把 `kline_update_dir` 指向恢复目录并启用 `json`。若回退版本无法理解新账户签名，应使用带兼容读取的版本，保持快照可查并暂停无法验证的交易。

## 测试与验收

以下为实施后的验收计划。SQL 在隔离数据库执行，网络响应使用合成样本或已有的脱敏固定样本。性能结果在实际测量后填写。

### 数据对账

下例从覆盖表独立计算日线末日和分钟完整日，从分钟表计算实际最后时间。预期无返回行。另需从两张行情表独立重算每个股票日的掩码和数量，再双向比对覆盖表，避免仅比对同一份派生数据。

```sql
WITH by_day AS (
    SELECT code,
           max(trade_date) FILTER (WHERE has_daily) AS d_last,
           max(trade_date) FILTER (WHERE minute_mask = 65535) AS m_complete
    FROM kline_coverage
    GROUP BY code
), by_minute AS (
    SELECT code, max(bar_time) AS m_last
    FROM kline_15m
    GROUP BY code
)
SELECT s.code, p.daily_latest, p.minute_latest, p.minute_complete_date
FROM stocks AS s
LEFT JOIN kline_sync_state AS p ON p.code = s.code
LEFT JOIN by_day AS d ON d.code = s.code
LEFT JOIN by_minute AS m ON m.code = s.code
LEFT JOIN kline_coverage AS c
    ON c.code = s.code AND c.trade_date = p.synced_through
WHERE p.code IS NULL
   OR p.daily_latest IS DISTINCT FROM d.d_last
   OR p.minute_latest IS DISTINCT FROM m.m_last
   OR p.minute_complete_date IS DISTINCT FROM d.m_complete
   OR (p.synced_through IS NOT NULL AND c.is_complete IS NOT TRUE)
ORDER BY s.code;
```

按股票对新旧规范化行集做双向差集，输出原库独有键、新库独有键及同键不同值。单独检查覆盖或任务中的孤立代码、主键冲突、无法换算的成交量、不可表示的金额、来源映射和未解释的空值变化。实际主键集合和有效业务字段应无未解释差异。

### 必测场景

| 测试 | 输入或故障注入 | 通过标准 |
| --- | --- | --- |
| 历史优先级 | 多段数据重叠，网页层修订旧日期 | 后配置合法记录胜出，冲突有明细 |
| 单位与缺失 | 手、股、万元、元、零值、缺失金额 | 结果与旧 API 一致，不重复换算，零和空有区别 |
| 竞价与完整性 | 09:25、09:30、15 根常规线加 1 根竞价 | 原时间保留，缺少的常规时点能准确指出 |
| 目标日期 | 周一 15:29、15:30、周末及双方无新增 | 按上海时间计算，核验上界和实际共同日分别保存 |
| 动态窗口 | 日线和分钟线末日不同，目标早于真实今天 | 独立起点，按真实今天估算，短响应不盲目扩窗 |
| 上游延迟 | 一侧先到、完整前缀后缺尾部 | 仅提交可推进的共同前缀，后续可重试 |
| 内部缺口 | 中间缺一根，后续日期又完整 | 该股行情及共同截止均不推进 |
| 重复点击 | 同一版本已共同核验至目标 | 该股行情请求 0 次，变化行 0，版本不变 |
| 重复写入和纠错 | 相同响应重放，再修订一根旧 K 线 | 重放无变化，修订仅改变对应记录，股票版本加一 |
| 原子性 | 写完日线后注入异常、提交后模拟断电 | 前者两侧均回滚，后者恢复已提交结果，计数不重复 |
| 任务控制 | 并发启动、取消、进程中断、重试 | 单任务约束生效，保留已提交结果，只重试未完成股票 |
| 读写并发 | 同步期间切股、筛选、创建练习 | 同一读事务不会混用提交前后的双周期记录 |
| 选股与回放 | 在截止日后追加极端价格 | 截止日及之前的信号和历史回放结果不变 |
| 旧模拟账户 | 切换存储、变更其他股票、变更本股 | 前两项不误冻结，真实本股变更按原规则冻结 |
| 回退演练 | 切换后有新增和历史修订，导出恢复 | 旧读取器对账无遗漏，原账户快照可查 |

现有回归入口可复用 [读取测试](../tests/test_data.py)、[位置测试](../tests/test_kline_positions.py)、[接口适配测试](../tests/test_kline_provider.py)、[同步测试](../tests/test_kline_sync.py)、[任务测试](../tests/test_kline_update.py)、[选股测试](../tests/test_screener.py) 和 [练习测试](../tests/test_paper.py)。后续以相同固定样本分别运行两种存储实现，再增加数据库特有的事务、恢复和迁移测试。

### 性能测量

先固定同一机器、磁盘、输入清单、依赖版本、线程数和缓存条件。100 只样本应覆盖长短历史、两市、停牌、新上市、缺分钟、跨来源、竞价和修订。样本通过后以全市场复测。分别报告冷启动与热缓存、多次重复的中位数和 P95，并列出测量次数。

| 场景 | 记录指标 | 判断依据 |
| --- | --- | --- |
| 首次导入及续跑 | 行数每秒、峰值内存、库含索引体积、临时空间、恢复时间 | 容量在可用预算内，重复导入不新增重复键 |
| 更新页概览 | 响应时间、读取表、扫描行数、文件访问次数 | 不打开历史 JSON，不扫描行情事实表 |
| 单股日线与分钟切换 | 查询、指标计算、序列化与页面可见时间 | 与原版本同输入比较，定位耗时阶段 |
| 全市场选股 | 读取列数、排序耗时、峰值内存、总耗时 | 结果完全一致，批量读取的收益可量化 |
| 全部已同步后再次点击 | 参与计划、跳过、网络请求和写入行数 | 已核验且版本未变的股票请求 0 次、行情写入 0 行 |
| 缺 1 天、5 天、30 天 | 初始及最终请求量、原始返回、过滤后、实际变更、扩窗次数 | 与动态公式及已知缺口一致 |
| 同步和查询并发 | 读请求 P95、排队时间、批次提交耗时、失败率 | 严格保持双周期一致性，再比较批次大小 |

为回答“同步为什么慢”，每股记录 `plan_ms`、`sohu_ms`、`sina_ms`、`validate_ms`、`queue_ms`、`commit_ms`。接口时间包含的退避等待单列说明。汇总同时记录任务墙钟时间、请求数、重试数、有效新增和修正行数。并发阶段会重叠，不能将各股票耗时简单相加当作总耗时。

### 切换门槛

- [ ] 原始历史和旧更新目录有可追溯的冻结清单，导入过程无源文件改写。
- [ ] 全量对账无未解释差异，所有丢弃、冲突、单位异常和精度异常均有处置结论。
- [ ] 双周期一致性、幂等、终止、崩溃恢复、练习兼容和无未来数据测试全部通过。
- [ ] 冷热缓存和全量基准报告已完成，关键页面无未解释的性能退化，磁盘和内存预算已确认。
- [ ] 演练过恢复副本和带新写入的反向导出，旧环境仍可启动，账本未被覆盖。
- [ ] 已验证正式服务独占写入口、任务明细可追踪、错误可重试。所有门槛通过后再启用正式写入。

## 实施顺序

下表为后续开发建议，新文件名均为拟议路径。每个阶段都以可单独验收和可回退为目标。

| 优先级 | 工作 | 涉及模块 | 交付与退出条件 |
| --- | --- | --- | --- |
| P0-1 | 运行环境、配置开关、连接生命周期和建表 | `app/config.py`、`app/database/connection.py`、`app/database/schema.sql` | 原 JSON 模式不受影响，独立环境可创建、关闭及重开测试库 |
| P0-2 | 预检、规范化、导入、覆盖和断点恢复 | `app/database/migration.py`、`app/data.py`、`app/kline_positions.py` | 100 股样本无损，完成初步容量和精度报告 |
| P0-3 | 只读行情仓库、影子比对、账户签名兼容 | `app/database/repository.py`、`app/main.py`、`app/paper.py`、`app/screener.py` | 全量历史对账通过，图表、选股、练习结果一致 |
| P1-1 | 增量计划、单写队列、成对事务和持久任务 | `app/database/writer.py`、`app/kline_sync.py`、`app/kline_update.py`、`app/kline_provider.py` | 隔离环境重放全部同步与故障用例，现有按钮和 API 兼容 |
| P1-2 | 最终追平、备份恢复、反向导出和受控切换 | 迁移工具、服务启动检查、操作文档 | 恢复演练通过，所有切换门槛达标 |
| P2 | 根据实测优化写入批量、数据排序、批量选股和离线导出 | 查询仓库、写入器、分析工具 | 每项优化有前后基准和正确性回归，不扩大首版切换范围 |

建议第一项开发交付为 **100 只股票的只读导入与差异报告**。先验证旧数据的单位、精度、竞价与来源能无损保存，再决定全量库布局、资源预算和切换时间。

## 参考资料

- [当前网页同步规则与 API](kline-update.md)、[内部接口约定](api-contract.md) 和 [模拟交易说明](paper-trading.md) 定义兼容边界。
- [DuckDB Python API](https://duckdb.org/docs/2.0/clients/python/overview) 说明目标版本的解释器要求和连接方式。
- [DuckDB 并发模型](https://duckdb.org/docs/2.0/connect/concurrency) 与 [Python 多线程访问](https://duckdb.org/docs/2.0/guides/python/multiple_threads) 用于核对单进程连接和线程使用方式。
- [索引与数据排序](https://duckdb.org/docs/2.0/guides/performance/indexing) 说明分区统计、主键索引及内存成本。
- [MERGE INTO](https://duckdb.org/docs/2.0/sql/statements/merge_into) 和 [事务管理](https://duckdb.org/docs/2.0/sql/statements/transactions) 说明条件合并与原子提交语义。实施时需按最终固定版本在隔离库执行并验证本文 SQL。
