# 网页同步 K 线

`/update` 页面用于把本地股票的日 K 和 15 分钟 K 线一起同步到最近可确认的完整日期。日常操作不需要选择周期或日期；旧的单周期手工 API 保留兼容。

## 使用流程

1. 启动 Stock Replay，在顶部点击“更新 K 线”。
2. 页面自动在后台扫描已有行情，显示已核验股票数、两个周期各自的截止范围和共同同步截止。概览使用已核验位置的缓存，每 25 秒刷新；每股同步前仍检查实际文件，外部修改不保证立即出现在概览中。扫描尚未完成时，日期仅代表已核验部分；“全部已核验”表示扫描完成，不代表全部股票已同步。
3. 点击“一键同步全部本地股票”。默认处理本地股票列表中接口支持的股票，不自动发现新的股票。只想同步部分股票时，展开“股票范围设置”，输入六位代码，支持逗号、空格或换行分隔。
4. 查看逐股进度及日 K、15 分钟、共同截止日期。结果包括“同步成功”“已核验无新增”“部分同步 / 待续接”和“未同步 / 失败”；错误、缺失分钟记录和接口窗口不足会显示在说明中。“未同步或待核验”数量也包含尚未扫描完成的股票。
5. 失败或中断后，使用“继续未同步与未完成股票”重试。刷新、关闭网页不会取消后台任务；本地服务需要保持运行。

一次只允许一个行情任务。停止任务会保留已经完成的股票；停止服务后，持久化的活动任务会标记为 `interrupted`，重启后可从任务记录继续重试。已成功同步或已核验无新增的股票不加入这次重试。

## 自动目标与共同完整日期

时间按上海时区计算：

| 发起同步的时间 | 自动目标 |
| --- | --- |
| 工作日 15:30 前 | 上一个工作日 |
| 工作日 15:30 及以后 | 当天 |
| 周六、周日 | 最近的工作日 |

这里的工作日先按周一至周五回退，**不把工作日直接当作证券交易日**。自动目标是请求上界；节假日、停牌和接口尚未返回的日期，以实际源数据为准。

每只股票从本地日 K 与 15 分钟 K 各自的末日分别续接，保留末日重叠核验，再按两边记录核验共同完整日期。只有两个周期都完整，才确认 `synced_through`。休市、停牌没有新增记录本身不等于失败；已经核验且无需新增的股票计入 `empty`。

只有实际共同截止已经达到目标日、且本地文件签名未变化时，重复点击才跳过网络。若两个接口同时暂未返回目标日，即使本次两边截止一致，下一次点击仍会重新检查，避免把接口延迟误记成永久完成。逐股“本次记录”含截止日重叠核验的记录，不代表全部都是新增时点。

如果接口仅在尾端存在延迟，例如日 K 只返回到 12 月 28 日、分钟 K 已返回到 12 月 29 日，可以先成对保存此前连续完整的共同区间到 12 月 28 日，裁掉本次下载中领先的 12 月 29 日数据。结果显示“部分同步 / 待续接”，不会把尾端缺失当作完全成功；再次点击一键同步或重试，会继续核验并续接。若缺失位于续接区间内部，或分钟窗口无法补齐内部缺口，则不提交该股票的新数据，保留明确的缺口原因。

## 行情接口与运行环境

已有 API 项目默认位于 `D:/work/python_work/stock_tool`，通过 `kline_project_dir` 配置。服务仅加载拉取模块，不执行该项目原来的批量保存脚本。

| 周期 | 来源 | 调用模块 |
| --- | --- | --- |
| 日 K | 搜狐 | `stock_tool/api/sohu_api.py` |
| 15 分钟 K | 新浪 | `stock_tool/fetch_kline_15m_sina.py` 中的 `fetch_bars` |

新浪接口为 `CN_MarketData.getKLineData`，参数包括 `symbol=sz000001` 或 `sh600519`、`scale=15`、`ma=no`。`datalen` 按本地分钟末日到真实当天的距离回推所需数量，必要时少量扩窗检查，上限 8000 根；不会每只股票固定请求 8000 根。即使同步目标是较早日期，接口返回的仍是从实际最新记录向前的窗口，因此请求量不能只按目标日期计算。

接口实际返回量可能小于请求量，不支持日期翻页或任意回补更早历史。同步时结合本地记录核验窗口能否覆盖所需区间，窗口不足不会被当成成功。

返回的 `coverage` 可包含 `mode=latest_window`、`requested_bars`、`returned_bars`、`available_start`、`available_end` 和 `message`，用于说明实际覆盖范围。新浪成交量按股读取，图表换算成手；成交额缺失时保持缺失，复权口径为 `unknown`。

在工作进程所用的 Python 环境安装依赖：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-update.txt
```

默认沿用启动网页服务的 Python；也可用 `kline_python` 配置已安装依赖的解释器完整路径。日 K 需要 pandas，15 分钟需要 requests。页面分别显示两个接口的文件和依赖状态，双周期同步需要两个接口都可用。

## 保存与恢复

原始历史文件保持只读。默认更新根目录是 `local_data/kline_updates`，由 `kline_update_dir` 配置，不能与源行情目录重叠。

| 更新目录中的内容 | 用途 |
| --- | --- |
| `d` | 合并后的日 K 更新文件 |
| `15m` | 合并后的 15 分钟更新文件 |
| `jobs` | 任务进度、逐股结果和日志 |
| `sync_state/{code}.json` | 逐股同步状态及共同截止位置 |
| `positions.sqlite3` | 已有文件的截止位置与覆盖范围索引 |
| `transactions/pair-*` | 成对提交的事务目录，完成提交或回滚后清理 |

**双周期同步以一只股票的共同完整区间为保存单位。** 两边均完成拉取、合并和完整性检查后，才成对提交。如果只有尾端一边延迟返回，允许保存之前连续完整的共同区间，并标记等待续接；不会单独保存领先周期的尾部。接口请求失败、续接区间内部缺分钟或滚动窗口不足而无法补齐内部缺口时，保留该股票原有的两边文件和已确认位置。已完成的其他股票保持保存。

合并以日期或完整时间戳为键，相同时点采用新记录，不删除区间外的旧记录。图表把更新目录作为最后优先级的覆盖层；保存成功后刷新相关缓存和股票列表。已有模拟账户引用的行情发生变化时，需要新建练习，旧账户记录保留。

`sync_state/{code}.json`、任务记录与 `positions.sqlite3` 保存在硬盘，刷新网页不重置这些位置。成对保存使用 `transactions/pair-*` 事务目录，提交成功或回滚后清理；异常退出留下的事务在服务重启时恢复。随后可继续核验已有位置，并从任务记录重试未完成股票。

位置索引复用已扫描文件的结果。页面概览通过只读 SQLite 连接一次取得已提交的快照，使用 WAL 支持与单股索引写入并发；不为概览逐一检查全库文件，也不等待扫描锁。返回 `cached=true` 并显示“截止位置缓存，每股同步前核验”，不承诺外部修改立即反映在概览中。每股同步前的 `snapshot` 仍检查该股源文件签名，显式 `summary(codes, verify_files=True)` 也保留文件签名校验。后台扫描尚未完成或发生错误时，前端明确标识部分核验，不能将缓存中的部分范围展示成全库同步结论。跨进程文件锁防止多个服务同时写入同一更新根目录。

## API

写操作使用与其他本地 API 相同的同源检查。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/kline-update/config` | 接口可用性、配置、自动目标及当前索引状态；触发后台核验已有数据 |
| `GET /api/kline-update/positions` | 轻量查询 `positions`、`indexing` 和 `sync_target` |
| `POST /api/kline-update/sync` | 创建双周期同步任务 |
| `GET /api/kline-update/jobs` | 查询最近 20 条任务摘要，最新在前 |
| `GET /api/kline-update/jobs/{id}` | 查询完整任务结果和日志 |
| `POST /api/kline-update/jobs/{id}/cancel` | 请求停止任务 |
| `POST /api/kline-update/jobs/{id}/retry` | 为失败、未同步及未处理股票创建重试任务 |

默认一键同步的请求体：

```json
{"scope": "all", "codes": []}
```

指定股票时：

```json
{"scope": "selected", "codes": ["002624", "000001"]}
```

`scope` 默认为 `all`；全量范围使用空 `codes`，指定范围要求六位股票代码列表。日期与周期由双周期同步流程确定，不需要传 `start`、`end` 或 `period`。并发任务会被拒绝，不会重复启动一轮下载。

### 配置与已有位置

`config` 保留 `project_available`、`dependencies`（每个周期的 `available` 与 `message`）、`project_dir`、`output_dirs`、`default_start`、`default_end`、`local_stock_count`、`notes`，新增 `sync_target`、`positions` 和 `indexing`。旧默认日期字段用于兼容旧调用方，页面一键流程不再使用它们。

`positions` 字段：

| 字段 | 含义 |
| --- | --- |
| `indexed`、`total` | 已核验股票数、应核验股票总数 |
| `daily_min`、`daily_max` | 已核验股票的日 K 截止位置范围 |
| `minute_min`、`minute_max` | 已核验股票的 15 分钟截止位置范围 |
| `synced_min`、`synced_max` | 已确认的两周期共同同步截止范围 |
| `unsynced` | 未同步或尚待核验的股票数，包含尚未完成扫描的股票 |
| `cached` | `true` 表示本次概览使用已核验快照，没有重新检查全库文件 |

没有确认位置时，相应日期可为空。`indexed < total` 时，日期范围只代表已核验部分；`unsynced` 包含尚待核验的股票，不能将其全部解释为已确认的下载失败。

`indexing` 包含 `status`（`idle`、`running`、`completed`、`failed`）、`processed`、`total` 和 `message`。前端独立轮询任务与位置：活动任务约每 1.5 秒刷新，空闲任务约每 6 秒刷新，`/positions` 每 25 秒刷新。位置查询较慢不会阻塞任务进度；手动“刷新状态”通过配置接口立即读取位置概览。连接失败时保留上次结果并标记状态待刷新。

### 任务与逐股结果

双周期任务使用 `mode="sync"`、`period="both"`，记录 `target_date`；`start` 为 `null`，`end` 为自动目标。其余字段包括 `id`、`scope`、`status`、`total`、`processed`、`succeeded`、`empty`、`failed`、`current_code`、`current_period`、`created_at`、`finished_at`、`message`、`results` 和 `logs`。时间戳使用中国时间。

进度按股票计数：`succeeded` 表示两周期共同同步成功，`empty` 表示已核验无新增，`failed` 包含尚待续接、数据缺口及请求错误。部分共同区间已保存但尾部仍等待接口的股票也计入 `failed`，因此 `failed` 本身不代表该股票绝对没有写入。`current_period` 可显示当前正在处理 `d` 或 `15m`。

状态包括 `queued`、`running`、`cancelling`、`completed`、`partial`、`failed`、`cancelled` 和 `interrupted`。逐股结果包含：

- `code`、`status`（`updated`、`empty`、`failed`）、`rows`；
- `daily_latest`、`minute_latest`、`synced_through`；
- `periods`，分别记录 `d` 与 `15m` 的 `rows`、`latest`；
- 可选的 `coverage`、`error` 和 `message`。

保存了共同完整区间但尾部仍不齐时，结果使用 `status="failed"`、`partial_sync=true`、`committed=true`；`synced_through` 和 `message` 明确说明已经共同保存到哪天、尾部仍在等待哪个接口。这类结果可重试，不写成功核验至目标日的 `checked_through` 去重状态，下一次同步仍会重新拉取。

前端保留旧单周期任务的显示方式。提交响应丢失时，会先查询后台任务；在无法确认后台状态期间禁止再次提交，连接恢复后再核对，避免误启动重复任务。

### 旧手工接口

`POST /api/kline-update/jobs` 继续接受：

```json
{
  "period": "d",
  "scope": "selected",
  "codes": ["002624"],
  "start": "2026-12-01",
  "end": "2026-12-25"
}
```

`period` 可为 `d` 或 `15m`。这个兼容接口仍按指定的单一周期和日期范围更新，不具有一键双周期的成对保存语义；网页日常入口不再主推它。新浪的日期范围只用于筛选其返回窗口，仍不能让接口回补窗口外历史。旧任务的取消与重试接口继续可用。

## 本地检查方式

使用隔离目录和合成行情运行相关 Python 回归：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_kline_*.py" -v
```

检查实际前端控制器的提交、核验位置、重试、断线恢复和旧任务兼容：

```powershell
node --check app/static/update.js
node scripts/check_update_page.cjs
```

`scripts/browser_update_smoke.py` 使用临时目录和合成下载检查真实页面与 API，需要安装 Playwright 及相应浏览器。以上为本地检查入口，真实接口可用性和实际行情覆盖需以运行时结果为准。
