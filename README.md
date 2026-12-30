# Stock Replay

Python 3 本地网页：查看 A 股历史日 K、15 分钟 K 线，按已有成交记录回放某一天的分时走势。行情保存在本地硬盘，历史 JSON 只读加载，按需读取逐笔成交 ZIP 内所选股票，无需整包解压；主动发起的网页更新写入独立目录。仓库包含程序、文档、测试和示例配置，行情、模拟账户、缓存及研究产物不提交。图表库随项目提供，查看已有行情可离线使用，拉取新行情需要联网。

## 启动

首次克隆并安装 Python 依赖（支持 Python 3.9 及以上）：

```powershell
git clone https://github.com/TokizakiMaya/Stock-Replay.git
cd Stock-Replay
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py
```

若行情硬盘路径与默认值不同，先按下节配置数据目录。后续运行只需执行 `run.py`。浏览器打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)，终端按 Ctrl+C 停止。已在本机 Python 3.9.13 下验证。

也可双击 `start.bat` 启动服务。若端口被占用，可用 `python run.py --port 8766`。无需 Node、前端构建或在线 CDN。

## 数据路径

默认读取现有硬盘上的八段日 K、五段 15 分钟 K 线及逐笔成交目录：

```text
D:\work\python_work\stock_tool\a_stock_history
D:\work\python_work\stock_tool\a_stock_history_15m
D:\work\python_work\stock_tool\a_stock_tick
```

各分段路径见 `config.example.json`。**实际覆盖范围以文件记录为准，目录名不代表准确日期边界。** 程序保留现有日 K 历史用于指标预热，直接读取原文件，不裁剪、搬迁或复制行情。

更换硬盘或盘符时，将 `config.example.json` 复制为 `config.json`，修改 `history_dirs`、`history_15m_dirs` 和 `tick_root` 为实际路径，例如 `E:/stock_tool/a_stock_tick`。`config.json` 仅保留在本机；没有逐笔资料时仍可使用日 K、15 分钟回放和模拟交易。

数据路径均可在 `config.json` 修改，也可以使用 `python run.py --config 路径`。日 K 为 `000001_kline.json`；成交优先读日期 ZIP 内的 `000001.csv`，兼容 UTF-8 BOM、UTF-8、GBK。索引与缓存写入项目 `.cache`，原数据不会修改。缓存目录不能设置在源目录内部；服务 `host` 仅支持本机的 `127.0.0.1` 或 `localhost`。

## 网页更新 K 线

顶部点击 **更新 K 线**，或打开本机服务的 [/update](http://127.0.0.1:8765/update) 页面，点击 **一键同步全部本地股票**。程序同时续接日 K 和 15 分钟 K 线，无需日常选择周期或日期。需要只同步部分股票时，展开“股票范围设置”，输入六位股票代码；全部本地股票不会自动发现未收录股票。

打开页面后，服务会在后台核验已有文件，显示日 K、15 分钟 K 的截止范围、两个周期共同同步的截止日期及已核验股票数。**扫描完成前的日期仅代表已核验部分，不能据此判断全库已同步。** 位置面板读取 SQLite 中已核验的缓存，每 25 秒刷新，不会每次扫描全库；每股真正同步前仍会检查实际文件，外部修改不保证立即反映在概览中。任务进度独立快速刷新，手动“刷新状态”可立即读取最新概览。目录名不作为行情截止日期；“全部已核验”也不等于全部股票已同步。“未同步或待核验”数量包含尚未完成扫描的股票，具体进度和缺口请查看逐股结果。

自动目标按上海时间确定：工作日 **15:30 前取上一工作日，15:30 及以后取当天；周末回退到最近的工作日**。这个目标是同步上界，节假日和停牌以接口实际返回为准。只有日 K 与相应 15 分钟记录共同完整的日期才作为同步截止；没有新增记录本身不等于失败。

**日 K 使用搜狐，15 分钟 K 线使用新浪。** 日 K 调用已有 `api/sohu_api.py`；15 分钟调用 `fetch_kline_15m_sina.py` 的 `fetch_bars`，使用 `scale=15`、`ma=no`。同步分别从本地日 K 与 15 分钟 K 各自的末日接续，保留末日重叠核验；分钟请求按真实当天回推所需数量，必要时少量扩窗检查，上限 8000 根。新浪仅返回最近的滚动窗口，实际返回量可能小于请求量，不能指定历史起止日期或翻页回补窗口外数据。窗口不足和缺失分钟记录会显示在股票结果中。

默认 API 项目为 `D:/work/python_work/stock_tool`（仓库 `TokizakiMaya/stock_tool`），仅加载需要的拉取模块，不执行原来的批量保存脚本。Python 默认沿用启动网页服务的解释器；用 `.venv/Scripts/python.exe -m pip install -r requirements-update.txt` 安装依赖（日 K 需要 pandas，15 分钟需要 requests），也可在 `config.json` 中用 `kline_python` 指向已装好依赖的 Python **完整路径**。两个接口都就绪后才可开始双周期同步。

每只股票按两个周期共同完整的日期成对保存。如果尾端只有一个接口返回了新日期，先保存此前连续完整的共同区间，裁掉本次下载中领先的尾部，并显示“部分同步 / 待续接”；再次点击同步或重试会继续拉取。例如分钟 K 已到 12 月 29 日、日 K 仅到 12 月 28 日，可先共同保存到 12 月 28 日。任一接口请求失败、续接区间内部缺分钟或窗口不足而无法补齐内部缺口时，不提交这只股票的新数据，保留原有两边。新记录按日期或完整时间戳合并，相同时点采用新值；已经完成的其他股票不受影响。新浪成交量按股读取，图表统一换算为手；缺失成交额不估算，复权口径标记为 `unknown`。

配置项 `kline_project_dir` 指定已有 API 项目；`kline_update_dir` 默认 `local_data/kline_updates`，必须与原行情目录分开。其中 `d`、`15m` 保存行情，`jobs` 保存任务，`sync_state/{code}.json` 记录逐股同步状态，`positions.sqlite3` 保存可复用的截止位置索引。`transactions/pair-*` 保存成对提交事务，提交成功或回滚后清理，异常退出后由重启恢复。原历史文件保持只读，图表优先读取合并后的更新记录。

一次只运行一个行情任务。任务在服务后台运行，页面显示逐股进度、两周期位置和缺口说明；刷新或离开网页不会取消任务。停止服务后，已完成的股票与同步位置保留，重启可从任务记录重试未同步和未完成股票。更新行情后，引用旧行情的模拟账户可能提示数据变化，需要新建练习。旧手工更新 API 仍兼容，接口与本地检查方式见 [网页同步说明](docs/kline-update.md)。

计划中的存储改造见 [DuckDB K 线存储与迁移方案](docs/duckdb-kline-storage.md)。当前版本仍使用 JSON 保存行情。

## 操作

- 顶部输入股票代码或名称进行搜索，默认展示完美世界 `002624`。
- 股票名称旁的 **上一支 / 下一支** 按本地股票代码升序切换，保留当前 K 线周期；在列表首尾相应按钮禁用。顺序基于日 K 与 15 分钟文件的完整股票列表，不限于搜索结果。
- **日 K**：红色空心上涨、绿色实心下跌；叠加 MA5/10/20/30、成交量及量均线、TRIX。拖动或缩放查看历史，十字光标联动，双击某天进入分时回放。
- **15 分钟**：在 K 线页切换周期，沿用蜡烛图、均线、成交量和 TRIX；均线周期按 K 线根数计算。横轴与悬停详情显示日期和时间，双击可回放该根 K 线所在交易日。所选周期无数据时提示缺失，可切回另一周期。
- **分时回放**：选择日期，载入后从开始位置暂停。蓝线表示成交记录价格，黄线表示累计加权均价估算，下面展示分钟成交量和 RSI6/12/24。
- 播放、暂停、倍速、上一条/下一条、进度条、时间定位、重置和到结束都作用于当前回放。午休跳过，09:25 记录单独显示且只统计一次。
- 股票或日期切换会终止旧会话；切回日 K 或隐藏网页时暂停播放。
- 日期列表来自实际 ZIP 文件，仍需载入时核实该股票是否在文件中；缺少数据会明确提示，不生成模拟走势。

## 数据口径

- 成交量单位为 **手**，成交额为 **元**；分时成交额按 `Σ价格×手数×100` 估算，黄均价线按 `Σ价格×手数÷Σ手数` 估算。
- 成交记录样例约三秒一条，并不保证覆盖交易所的每一笔原始成交。不能由这些数据完整恢复五档盘口或所有盘中极值。
- 日 K 按源文件绘制，复权口径尚未确认。缺少可确认的昨收时仍显示原始价格，但不显示百分比轴。
- 15 分钟数据通过 `history_15m_dirs` 配置五个目录。以记录内完整时间戳合并，覆盖范围取文件内容而非目录名。当前样本元数据为 `adjust=none`，标为不复权；成交量由股除以 100 换算成手。金额缺失保持为空，不用收盘价猜算；涨跌额/幅度为相对上一根 K 线收盘，首根为空。
- 源数据中存在的 09:30 集合竞价 K 线会保留。因此部分交易日可能有 17 根记录，不强制改成每天 16 根。
- 回放只返回当前时间和游标允许显示的数据，价格轴不借用全天高低价。只有到结束才展示历史日 K 与回放聚合结果的差异。
- 已核实样本：`002624 / 2025-09-01` 有 4,644 条记录，量 624,113 手；成交聚合最低 16.08，日 K 最低 16.06。回放估算金额 1,017,177,821 元，与日 K 相差 4,879 元，保留差异。
- 价格和成交量 MA 使用简单平均；TRIX 为三重 EMA(12) 的变化率，TRMA 为 20 期简单平均；RSI 使用分钟收盘价和 Wilder 平滑，不足预热长度显示为空。
- MACD 金叉只由日 K 计算，至少需要 35 根有效日 K 才能确认第一次交叉。不足预热长度时不生成信号，也不使用后续数据补齐。15 分钟 K 线不参与 MACD 计算；日后更换或裁剪日 K 历史会改变 EMA 的初始值，应使用相同数据范围比较指标。

首版 HTTP 回放帧采用完整前缀快照，客户端直接替换当前图表数据，避免回退、同分钟更新或乱序请求带来的重复累计。每个浏览器会话独立，闲置 30 分钟后过期，最多保留 32 个会话。

## 15 分钟模拟交易与同步日 K

打开 [模拟交易](http://127.0.0.1:8765/practice)，或在首页切换到 **15 分钟** 后点击“模拟交易”进入当前股票练习。同一图表区域左侧为日 K 主图，右侧为较小的当天 15 分钟图，附带成交量、MA5/10/20 和买卖标记；窄屏可横向滚动图表区域。右图蜡烛按左图的间距紧凑排列，只有少数阶段时也不拉伸铺满。

1. 选择股票和开始日期，默认从“当天第一根（自动）”开始，也可选择具体时刻；设置初始资金（默认 10 万元）后开始新练习。日期留空时从最近约 20 个有数据日期之前开始。
2. **右侧 15 分钟图只显示当天已走过的阶段，左侧当天日 K 随之实时更新。** 当天开高低收、成交量及均线仅使用已展示数据，不读取当天后续行情。首阶段使用源数据中当天真实存在的第一根，可能是 09:25、09:30 或 09:45。“下一阶段”逐根揭示数据，当天末根之后继续推进会自动进入下一有数据日的第一根。“下一天”直接跳过当天剩余阶段；刚结束日期使用完整历史日 K，新的一天从首阶段合成。自动推进同样支持跨日，到全部数据末尾停止。
3. 输入 100 股整数倍的数量进行模拟买入、卖出，按当前阶段 K 线收盘价成交。默认采用简化 T+1，当天买入需进入之后有分钟数据的日期才能卖出。页面显示现金、持仓、可卖数量、成本、盈亏和成交记录。
4. **MACD 金叉只用日 K 计算，15 分钟仅用于回放。** 每次金叉是独立的“信号点”，同一股票可以出现多个信号。选择最近 1 / 3 / 5 / 10 / 20 个历史日 K 日期窗口扫描，信号价与 DIF/DEA 均为金叉当时的数值；后续死叉或价格变化不会删除旧信号。
5. 操作区的 **上一个 / 下一个信号点** 按信号时间、股票代码顺序切换。每次创建独立练习，图表精确截止到信号日 **15:00 收盘**，信号日使用计算 MACD 的日 K 源数据，之后的价格需通过下一阶段/下一天展开。原持仓与成交保留；回放推进后仍可浏览冻结的信号列表，缺少收盘阶段的信号自动跳过。
6. 刷新网页、重启服务器后可恢复练习。新建或切股使用独立资金并保留旧记录。练习只向前推进，重来需新建。

模拟账户与行情快照默认存入项目 `local_data/paper.sqlite3`，可用配置项 `paper_db` 修改，不能放到源数据目录内。浏览器仅保存最近账户标识；原始行情文件保持只读。旧账户引用的源文件发生变化时暂停交易和推进，仍可查看保存的记录并另开新练习。

本功能按原价进行单股票练习，不处理除权分红、手续费、滑点、涨跌停排队或成交容量。竞价 K 线保留源时间，09:30 不改标成 09:25，也不补造缺失的竞价数据。完整规则、API 和验收方式见 [模拟交易说明](docs/paper-trading.md)。

## 验证

运行计算、读取及 API 测试：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-analysis.txt httpx==0.28.1
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

接口说明在运行后的 [/api/docs](http://127.0.0.1:8765/api/docs)。详细开发计划见 [docs/implementation-plan.md](docs/implementation-plan.md)，内部接口说明见 [docs/api-contract.md](docs/api-contract.md)。

真实数据验收：`.\.venv\Scripts\python.exe scripts/verify_sample.py`。浏览器验收：启动服务后，使用已安装 Playwright 的 Python 运行 `python scripts/browser_smoke.py`；默认使用本机 Edge，也可传入 `--channel chrome`。截图保存在忽略提交的 `artifacts` 目录。

周期切换与上一支/下一支验收：`python scripts/browser_kline_smoke.py`，同样需要服务已启动以及 Playwright + Edge。

模拟交易真实数据验收：`.\.venv\Scripts\python.exe scripts/verify_paper_sample.py`，使用临时账本核对双图、T+1、成交和持久恢复。前端异步交互回归：`node scripts/check_practice_page.cjs`（仅开发验证需要 Node）。

第一版验证结果和样本限制见 [docs/verification.md](docs/verification.md)。

## 分析 1：15 分钟放量时间与后续表现

研究代码只读本地行情，按“截至 10:00 放量且此后未再触发、午间首次放量、尾盘首次放量、早尾均放量”等形态比较当天及未来 1、2、3、5、10 个市场交易日。放量量比使用此前连续 20 个市场日的同槽位成交量中位数，主阈值 2 倍，1.5/3 倍作固定敏感性检查。早盘价格状态另分守住、回落、跌破。完整口径见 [执行契约](docs/analysis-01-execution-contract.md)，源数据限制见 [数据审计](docs/analysis-01-data-audit.md)。

生成结果后，可从首页“分析 1”进入 [http://127.0.0.1:8765/analysis01](http://127.0.0.1:8765/analysis01)。结果页可按阈值、年份区间、来源、期限及收益分布样本切换。SQLite、CSV、运行清单、排除原因、图表和独立 HTML 存在 `artifacts/analysis01/full`；该目录不加入 Git。收益是经过价格核验后的原价价格变化，不含分红、交易费用或成交可执行性，不能直接解释为策略回报。

复现本次研究（已有同名输出时会校验参数和源文件快照后断点续算）：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-analysis.txt
.\.venv\Scripts\python.exe scripts/audit_analysis01.py --output artifacts/analysis01/calendar-new.json --cross-check-engine
.\.venv\Scripts\python.exe scripts/run_analysis01.py --calendar artifacts/analysis01/calendar-new.json --output artifacts/analysis01/reproduction --workers 4
.\.venv\Scripts\python.exe scripts/summarize_analysis01.py --database artifacts/analysis01/reproduction/observations.sqlite --output artifacts/analysis01/reproduction/statistics
.\.venv\Scripts\python.exe scripts/check_analysis01_common_cohort.py --database artifacts/analysis01/reproduction/observations.sqlite --output artifacts/analysis01/reproduction/statistics
.\.venv\Scripts\python.exe scripts/plot_analysis01.py --directory artifacts/analysis01/reproduction
.\.venv\Scripts\python.exe scripts/build_analysis01_page.py --run-dir artifacts/analysis01/reproduction
```

每次重新审计会更新证据文件，因此复现示例使用新日历和新输出目录；不要覆盖已经完成运行的证据。默认配置的日历审计根目录是 `D:\work\python_work\stock_tool`，可通过 `--base` 修改；批处理读取 `config.json`（或 `--config`），二者应指向同一数据集。更换硬盘上的行情范围后，重新分析会建立新的源文件快照，结果应单独保存。批处理要求预留至少 12 GiB 空间，使用有界进程池；`progress.json` 保存进度，每只股票在事务中写入，重启不会重复插入。文件变化或引擎/参数不一致时拒绝混用旧结果。

主网页固定读取 `artifacts/analysis01/full/report.html`。其他输出目录的报告可直接打开 HTML；生成器的具体参数见 `--help`。研究为本地历史样本的回顾性分组验证，时间划分不等同于真正的前瞻实验。

本次已完成的实测结论见 [分析 1 验证报告](docs/analysis-01-results.md)，独立复核见 [统计解释评审](docs/analysis-01-review.md)。

## 第三方许可

图表使用 Apache ECharts 5.6.0，项目本地副本在 `app/static/vendor`，包含对应的 Apache-2.0 许可证及 NOTICE。Python 依赖保留各自许可证。
