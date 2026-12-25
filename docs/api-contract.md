# Implementation contract

Internal coordination contract. JSON uses snake_case. Python 3.9 compatible. All numeric output must be finite; missing values are null.

## Repository (`app/data.py`, `app/config.py`)

`Settings` has `history_dirs: List[Path]`, `history_15m_dirs: List[Path]`, `tick_root: Path`, `cache_dir: Path`, `paper_db: Path`, `host`, `port`. `load_settings(path=None)` loads config.json or defaults pointing at existing user data. `paper_db` defaults to `local_data/paper.sqlite3`; neither cache nor ledger may be located within any source directory.

`Repository(settings)` methods:
- `catalog() -> list[{code,name}]` complete union of local daily/minute codes, sorted, with no search limit.
- `stocks(query='', limit=50) -> list[{code,name}]`
- `daily(code) -> {code,name,rows:[{date:'YYYY-MM-DD',open,high,low,close,volume,amount,change,change_pct,turnover_pct}],warnings:[]}`. amount in yuan, volume in hands. Rows ascending. Invalid/missing amount may be null. Throws ValueError / FileNotFoundError with readable Chinese text.
- `replay_dates(code) -> {dates:[YYYY-MM-DD],verified:false}` sorted ascending; dates are ZIP candidates, actual member availability checked on creation. Results may include status warnings. Do not open every ZIP for every stock search.
- `ticks(code,date) -> {ticks:[{time:'HH:MM:SS',seconds:int,price:number,volume:number,side:'buy'|'sell'|'neutral',sequence:int}],warnings:[],source:str}` sorted stable, no dedup.

## Indicators / replay (`app/indicators.py`, `app/replay.py`)

`daily_indicators(rows) -> {ma5:[],ma10:[],ma20:[],ma30:[],vma5:[],vma10:[],vma20:[],trix:[],trma:[]}` aligned to rows.

`ReplaySession(code, date, name, ticks, daily_rows, warnings=None)` independent of HTTP. Exposes `id`, `control(action, value=None)`, `frame()`, `last_access`. Thread safety inside session. Action values: play, pause, reset, step (value +1/-1), seek (value time string HH:MM:SS), progress (value 0..1 trading-clock proportion), end, speed (value 1/5/10/30/60). Python monotonic clock drives playback; frame advances when playing. End is paused/completed. Every returned frame is a full replacement snapshot (simpler reliable initial implementation); no incremental client merge. Serialize only prefix.

Frame:
```json
{
  "id":"uuid", "code":"002624", "name":"完美世界", "date":"2025-09-01",
  "version":1, "status":"paused|playing|completed", "speed":10,
  "cursor":0, "total":4644, "time":"09:25:00", "progress":0,
  "reference":16.66, "warnings":[],
  "summary":{"open":null,"high":null,"low":null,"close":null,"volume":0,"amount":0,"average":null,"change":null,"change_pct":null},
  "points":[{"time":"09:30:00","x":5,"price":16.7,"average":16.7}],
  "minutes":[{"time":"09:30","x":5,"volume":10,"buy":3,"sell":7,"neutral":0,"close":16.7,"rsi6":null,"rsi12":null,"rsi24":null}],
  "trades":[{"time":"09:30:00","price":16.7,"volume":10,"side":"buy"}],
  "axis":{"min":0,"max":245,"ticks":[[0,"09:25"],[5,"09:30"],[125,"11:30 / 13:00"],[245,"15:00"]]},
  "comparison":null
}
```

Trading coordinate minutes: 09:25=0,09:30=5,11:30=125,13:00=125,15:00=245. Pre/post times outside normal hours retained and extend axis. Reference may be null if absent/conflicting. Trades last 80 visible rows newest first. Comparison only after end: `{historical:{open,high,low,close,volume,amount},replayed:{...},differences:[{field,historical,replayed,difference}]}`. RSI uses minute closes excluding pre-session. Current minute can update. No future summary or price extrema in frame.

If source records actually occur inside lunch (11:30 < time < 13:00), both playback and plotted coordinates retain that interval: 09:25=0,09:30=5,11:30=125,13:00=215,15:00=335. `axis.ticks` then contains separate 11:30 and 13:00 entries; frontend labels and coordinate-to-time conversion must honor these ticks instead of assuming compressed lunch. Such exceptional records are marked `phase: "lunch"` and do not add RSI periods.

## HTTP (`app/main.py`)

- GET /api/status -> {history_available,tick_available,python, warnings:[]}
- GET /api/stocks?q= -> {stocks:[{code,name}]}
- GET /api/stocks/{code}/daily -> repository result plus `indicators:daily_indicators(rows)`
- GET /api/stocks/{code}/klines?period=d|15m -> {code,name,period,rows,indicators,warnings,price_basis}. Indicators align to every bar. 15m rows have `date` plus full `time: YYYY-MM-DD HH:MM:SS`; volume is normalized to hands, amount is yuan or null, change/change_pct are relative to the previous bar close (first null). Optional start/end filter by trading date after full indicator warm-up. Source timestamps including 09:30 auction bars remain distinct.
- GET /api/stocks/{code}/neighbors -> {previous:{code,name}|null,next:{code,name}|null,index:1-based|null,total:int}. Uses the complete union of daily and 15m stock indices, ascending by code. No wrap at endpoints; absent current code uses insertion neighbors and null index.
- GET /api/stocks/{code}/replay-dates -> above
- POST /api/replays body `{code,date}` -> full frame
- POST /api/replays/{id}/control body `{action,value?}` -> full frame
- GET /api/replays/{id}/frame -> full frame
- DELETE /api/replays/{id} -> {ok:true}
- errors JSON `{detail:Chinese string}` and appropriate 400/404/422/500 status.

The persistent 15-minute paper-trading page is served at `/practice`. Its `/api/paper/accounts` endpoints, synchronized chart frame, version checks, idempotency, and simplified trading rules are documented in [paper-trading.md](paper-trading.md). Paper accounts are independent of the in-memory tick replay sessions and do not expire after 30 minutes. Creation accepts either `start_date` (first actual bar on that date) or exact `start_time`. The smaller right-hand minute chart contains only the current date's visible stages. The left-hand daily chart contains earlier dates plus one current-day candle aggregated only from visible stages, with `partial`, `complete`, `as_of`, `observed_bars`, `expected_bars`, and `source: visible_minutes`. Real 09:25/09:30 auction records are preserved with their source labels and included in the aggregate. `step` crosses to the next date after the current day's last bar; `next_day` skips the rest of the current date. `day_progress` and `can_next_day` describe the available navigation.

## Frontend (`app/static/index.html`, `styles.css`, `app.js`)

The legacy stock-switch API `/api/paper/accounts/{id}/switch` remains compatible, but the practice toolbar now navigates daily signal events. `POST /api/paper/accounts/{id}/signals` accepts `expected_version,request_id,job_id` and exactly one of `signal_id` or `direction:previous|next`. Direction may include `current_signal_id`; without one it starts at the first/last event. Only a completed server-owned job is accepted. Sort by signal_time then code, preserve multiple events per stock, skip missing 15:00 replay stages in direction mode, never substitute a future timestamp. Return a new independent frame at signal_time, plus `navigation:{from_code,skipped}` and persistent `signal` metadata. The source account is unchanged. Plans/creation IDs persist across retries and process restart. Creation validates the event using only its daily snapshot prefix.

`GET /api/paper/screens?account_id=...` lists retained jobs newest first, with optional account filtering. The browser stores only a job ID and recovers the task after refresh. Missing/expired jobs allow a new scan.

MACD screening: `POST /api/paper/screens` accepts `account_id,period:d,lookback:1..20`; period 15m is rejected. GET `/api/paper/screens/{id}` polls; POST `/api/paper/screens/{id}/cancel` cancels. The server fixes window_start and daily_as_of using the source account's prior completed daily dates. Jobs contain `id,status,account_id,as_of,window_start,daily_as_of,period,lookback,scanned,total,matched,matched_stocks,skipped,results,error`. Results are events `{signal_id,code,name,period,signal_time,date,close,dif,dea,hist}`; signal_time is that day at 15:00, and values are from the event bar, never from a later bar. MACD 12/26/9 uses mean-seeded EMA; every actual crossing from previous DIF<=DEA to current DIF>DEA in the fixed date window is retained. Later death crosses, missing latest bars or price changes never erase historical events. No intraday inputs enter MACD. The frozen pool remains navigable after replay advances. At a signal's initial close, daily.rows uses the known source daily candle with source:daily_signal_close; before any later day's close, the existing visible-minute aggregation still applies. See [paper-trading.md](paper-trading.md).

ECharts loaded locally from `/static/vendor/echarts.min.js` (root agent provisions). Native HTML/CSS/JS. Default stock 002624, default daily tab. Daily doubleclick date or date selection -> replay. Candidate date member absent -> readable failure. Replay polling at 200ms, never concurrent polling/control; generation guards on async stock/date switching; delete old session. All replay arrays replace existing chart arrays (`notMerge` or replacement series) on seek/reset. Fixed full-session x-axis, y range based only visible price/reference. Frontend does no financial indicator calculation. No external CDN/fonts. Attractive white financial terminal UI, red up/green down. Root owns app/main.py, run.py, README, dependencies, integration/browser tests. Other owners follow assigned files.
