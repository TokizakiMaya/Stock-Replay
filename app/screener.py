"""Bounded background MACD screening at an immutable practice timestamp."""

import copy
import re
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .indicators import finite_number, macd


TERMINAL = {"completed", "cancelled", "failed"}
MAX_JOBS = 8
MAX_WARNINGS = 8


class _SkipStock(ValueError):
    def __init__(self, message, source_warnings=0):
        super().__init__(message)
        self.source_warnings = source_warnings


def _strict_time(value, pattern, label):
    if not isinstance(value, str):
        raise ValueError(label + "格式不正确")
    try:
        parsed = datetime.strptime(value, pattern)
    except ValueError:
        raise ValueError(label + "格式不正确")
    if parsed.strftime(pattern) != value:
        raise ValueError(label + "格式不正确")
    return value


def _daily_prefix(rows, cutoff):
    """Stop at damaged data while preserving the already valid prefix."""
    selected = sorted((row for row in rows if isinstance(row, dict)
                       and isinstance(row.get("date"), str) and row["date"] <= cutoff),
                      key=lambda row: row["date"])
    prices, valid_rows, warnings = [], [], []
    for index, row in enumerate(selected):
        try:
            _strict_time(row["date"], "%Y-%m-%d", "行情日期")
        except ValueError:
            warnings.append("存在无效日期，仅计算其之前的有效日 K")
            break
        if index + 1 < len(selected) and selected[index + 1]["date"] == row["date"]:
            warnings.append("存在重复日期，仅计算该日期之前的有效日 K")
            break
        price = finite_number(row.get("close"))
        if price is None or price <= 0:
            warnings.append("存在无效收盘价，仅计算其之前的有效日 K，既有信号保留")
            break
        prices.append(price)
        valid_rows.append(row)
    return valid_rows, prices, warnings


def _signal_scan(rows, code, name, window_start, cutoff):
    """Calculate historical events; later invalid rows cannot erase them."""
    valid_rows, prices, warnings = _daily_prefix(rows, cutoff)
    indicator = macd(prices)
    dif, dea = indicator["dif"], indicator["dea"]
    signals = []
    for index in range(1, len(valid_rows)):
        row = valid_rows[index]
        if row["date"] < window_start:
            continue
        if all(value is not None for value in (dif[index - 1], dea[index - 1], dif[index], dea[index])):
            if dif[index - 1] <= dea[index - 1] and dif[index] > dea[index]:
                volume = finite_number(row.get("volume"))
                if volume is None or volume <= 0:
                    warnings.append("%s 没有有效成交量，该日不生成信号点" % row["date"])
                    continue
                signals.append({"signal_id": "%s_d_%s" % (code, row["date"].replace("-", "")),
                                "code": code, "name": name, "period": "d",
                                "signal_time": row["date"] + " 15:00:00", "date": row["date"],
                                "close": prices[index], "dif": dif[index], "dea": dea[index],
                                "hist": indicator["hist"][index]})
    return signals, warnings, len(valid_rows)


def daily_signal_points(rows, code, name, window_start, cutoff):
    """Pure, prefix-only daily MACD events in the inclusive date window."""
    _strict_time(window_start, "%Y-%m-%d", "信号窗口起始日期")
    _strict_time(cutoff, "%Y-%m-%d", "历史日 K 截止日期")
    if window_start > cutoff:
        raise ValueError("信号窗口起始日期不能晚于截止日期")
    return _signal_scan(rows, code, name, window_start, cutoff)[0]


class MacdScreenService:
    """One worker; every public response is an independent JSON-safe snapshot.

    Cancellation freezes the published partial results immediately. A file
    already being read may finish, but its results cannot mutate the cancelled
    job. The slot remains busy until that worker exits.
    """

    def __init__(self, repo):
        self.repo = repo
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="macd-screen")
        self._jobs = OrderedDict()
        self._events = {}
        self._active = None
        self._closed = False

    @staticmethod
    def _context(context, period, lookback):
        if period != "d":
            raise ValueError("MACD 信号点仅按日 K 计算，15 分钟不参与筛选")
        if isinstance(lookback, bool) or not isinstance(lookback, int) or not 1 <= lookback <= 20:
            raise ValueError("信号日期窗口必须为 1 至 20 根已完成日 K")
        if not isinstance(context, dict):
            raise ValueError("缺少当前模拟账户的筛选时点")
        account_id = context.get("account_id")
        if not isinstance(account_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", account_id):
            raise ValueError("筛选账户编号格式不正确")
        as_of = _strict_time(context.get("as_of"), "%Y-%m-%d %H:%M:%S", "筛选时点")
        daily_as_of = _strict_time(context.get("daily_as_of"), "%Y-%m-%d", "历史日 K 截止日期")
        if daily_as_of >= as_of[:10]:
            raise ValueError("日 K 筛选截止日期必须早于当前回放日期，不能使用当天全天行情")
        window_start = context.get("window_start")
        if window_start is not None:
            window_start = _strict_time(window_start, "%Y-%m-%d", "信号窗口起始日期")
            if window_start > daily_as_of:
                raise ValueError("信号窗口起始日期不能晚于截止日期")
        return {"account_id": account_id, "as_of": as_of, "daily_as_of": daily_as_of, "window_start": window_start}

    def start(self, context, period="d", lookback=1):
        context = self._context(context, period, lookback)
        with self._lock:
            if self._closed:
                raise ValueError("MACD 筛选服务已关闭")
            if self._active is not None:
                raise ValueError("已有 MACD 筛选正在运行，请等待完成；取消后请等待当前读取结束")
            while len(self._jobs) >= MAX_JOBS:
                oldest = next((key for key, value in self._jobs.items() if value["status"] in TERMINAL), None)
                if oldest is None:
                    raise ValueError("MACD 筛选任务已满，请等待已有任务结束")
                del self._jobs[oldest]
            job_id = uuid.uuid4().hex
            job = {"id": job_id, "status": "queued", **context, "period": period, "lookback": lookback,
                   "scanned": 0, "total": 0, "matched": 0, "matched_stocks": 0, "skipped": 0, "results": [], "error": None,
                   "warnings": [], "warning_count": 0}
            self._jobs[job_id] = job
            event = threading.Event()
            self._events[job_id] = event
            self._active = job_id
            try:
                self._executor.submit(self._run, job_id, event)
            except Exception:
                self._active = None
                self._events.pop(job_id, None)
                del self._jobs[job_id]
                raise
            return copy.deepcopy(job)

    def _job(self, job_id):
        if not isinstance(job_id, str) or job_id not in self._jobs:
            raise FileNotFoundError("未找到该 MACD 筛选任务，较早的已结束任务可能已清理")
        return self._jobs[job_id]

    def get(self, job_id):
        with self._lock:
            return copy.deepcopy(self._job(job_id))

    def list_jobs(self, account_id=None):
        with self._lock:
            return copy.deepcopy([job for job in reversed(list(self._jobs.values()))
                                  if account_id is None or job["account_id"] == account_id])

    def cancel(self, job_id):
        with self._lock:
            job = self._job(job_id)
            if job["status"] not in TERMINAL:
                self._events[job_id].set()
                job["status"] = "cancelled"
            return copy.deepcopy(job)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._active is not None:
                self._events[self._active].set()
                self._jobs[self._active]["status"] = "cancelled"
        self._executor.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _warn(job, text):
        job["warning_count"] += 1
        if len(job["warnings"]) < MAX_WARNINGS:
            job["warnings"].append(text)

    def _run(self, job_id, event):
        try:
            with self._lock:
                if event.is_set():
                    return
                job = self._jobs[job_id]
                job["status"] = "running"
                context = {key: job[key] for key in ("account_id", "as_of", "daily_as_of", "window_start")}
                period, lookback = job["period"], job["lookback"]
            # Directory/index discovery can be expensive too; keep it off the
            # request thread and use the full catalog, never a search limit.
            catalog = self.repo.catalog()
            if not isinstance(catalog, (list, tuple)):
                raise ValueError("股票目录格式无效")
            stocks, seen = [], set()
            for item in catalog:
                if not isinstance(item, dict) or not isinstance(item.get("code"), str) or not re.fullmatch(r"[0-9]{6}", item["code"]):
                    raise ValueError("股票目录包含无效代码")
                if item["code"] not in seen:
                    stocks.append({"code": item["code"], "name": str(item.get("name") or item["code"])})
                    seen.add(item["code"])
            with self._lock:
                if event.is_set():
                    return
                job["total"] = len(stocks)
            for stock in stocks:
                if event.is_set():
                    break
                result, reason, source_warnings, data_warnings = [], None, 0, []
                try:
                    result, source_warnings, data_warnings = self._evaluate(stock, context, period, lookback)
                except _SkipStock as exc:
                    reason, source_warnings = str(exc), exc.source_warnings
                except FileNotFoundError:
                    reason = "缺少该周期行情"
                except Exception as exc:
                    reason = "行情读取或计算失败（%s）" % type(exc).__name__
                with self._lock:
                    if event.is_set():
                        break
                    job["scanned"] += 1
                    if source_warnings:
                        self._warn(job, "%s：源数据读取器报告 %d 条数据提示" % (stock["code"], source_warnings))
                    for warning in data_warnings:
                        self._warn(job, stock["code"] + "：" + warning)
                    if reason:
                        job["skipped"] += 1
                        self._warn(job, stock["code"] + "：" + reason)
                    elif result:
                        job["results"].extend(result)
                        job["results"].sort(key=lambda signal: (signal["signal_time"], signal["code"]))
                        job["matched"] = len(job["results"])
                        job["matched_stocks"] += 1
            with self._lock:
                if not event.is_set():
                    job["status"] = "completed"
                    if self._active == job_id:
                        self._active = None
        except Exception as exc:
            with self._lock:
                if not event.is_set():
                    self._jobs[job_id]["status"] = "failed"
                    self._jobs[job_id]["error"] = "无法完成股票目录扫描（%s）" % type(exc).__name__
                    if self._active == job_id:
                        self._active = None
        finally:
            with self._lock:
                if self._active == job_id:
                    self._active = None
                self._events.pop(job_id, None)

    def _evaluate(self, stock, context, period, lookback):
        payload = self.repo.daily(stock["code"])
        source_warnings = len(payload.get("warnings") or [])
        cutoff = context["daily_as_of"]
        rows = []
        for row in payload["rows"]:
            stamp = row.get("date")
            if not isinstance(stamp, str) or stamp > cutoff:
                continue
            rows.append(row)
        rows.sort(key=lambda row: row["date"])
        if not rows:
            raise _SkipStock("截止日期之前没有已完成日 K", source_warnings)
        # The production API supplies one calendar window shared by all stocks.
        # Direct callers without a window retain the older last-N-dates input.
        window_start = context.get("window_start") or rows[max(0, len(rows) - lookback)]["date"]
        signals = daily_signal_points(rows, stock["code"], stock["name"], window_start, cutoff)
        valid_rows, _, data_warnings = _daily_prefix(rows, cutoff)
        if len(valid_rows) < 35:
            raise _SkipStock("有效历史不足 35 根，MACD 尚不能确认交叉", source_warnings)
        if any(row["date"] >= window_start and (finite_number(row.get("volume")) or 0) <= 0 for row in valid_rows):
            data_warnings.append("窗口内有日 K 缺少有效成交量，对应日期不生成信号点")
        return signals, source_warnings, data_warnings
