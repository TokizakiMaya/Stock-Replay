"""Local, cancellable download jobs. Historical source directories stay untouched."""
import copy
import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .config import PROJECT_ROOT
from .kline_positions import PositionIndex

ACTIVE = {"queued", "running", "cancelling"}


class UpdateConflict(ValueError):
    pass


class UpdateCancelled(Exception):
    pass


def china_today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def sync_target_date(at=None):
    zone = timezone(timedelta(hours=8))
    moment = at or datetime.now(zone)
    moment = moment.replace(tzinfo=zone) if moment.tzinfo is None else moment.astimezone(zone)
    target = moment.date()
    if (moment.hour, moment.minute) < (15, 30):
        target -= timedelta(days=1)
    while target.weekday() >= 5:
        target -= timedelta(days=1)
    return target


def now(timespec="seconds"):
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec=timespec)


def atomic_json(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(path))
    finally:
        temporary.unlink(missing_ok=True)


def validate_request(period, scope, codes, start, end):
    if period not in {"d", "15m"} or scope not in {"selected", "all"}:
        raise ValueError("请选择有效的周期和股票范围")
    for value in (start, end):
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError("日期请使用 YYYY-MM-DD")
    if start > end or start < "1990-01-01" or end > china_today().isoformat():
        raise ValueError("日期范围无效：开始日期须不早于 1990 年，结束日期不能晚于今天")
    if (date.fromisoformat(end) - date.fromisoformat(start)).days > 3660:
        raise ValueError("单次最多更新 10 年，请分段更新")
    if not isinstance(codes, list) or len(codes) > 10000:
        raise ValueError("股票代码须为列表，最多 10000 只")
    if any(not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) for code in codes):
        raise ValueError("股票代码必须是六位数字")
    if scope == "selected" and not codes:
        raise ValueError("请填写至少一个股票代码")
    if scope == "all" and codes:
        raise ValueError("全部本地股票模式请勿同时指定代码")


def row_key(row, period):
    if not isinstance(row, dict):
        raise ValueError("K 线记录格式无效")
    if period == "d":
        raw = str(row.get("day", ""))
        parsed = datetime.strptime(raw, "%Y%m%d")
        if parsed.strftime("%Y%m%d") != raw:
            raise ValueError("日 K 日期无效")
        key = parsed.strftime("%Y-%m-%d")
    else:
        key = row.get("time")
        if not isinstance(key, str):
            raise ValueError("15 分钟 K 线缺少完整时间")
        parsed = datetime.strptime(key, "%Y-%m-%d %H:%M:%S")
        if parsed.strftime("%Y-%m-%d %H:%M:%S") != key:
            raise ValueError("15 分钟时间格式无效")
        if parsed.second or (parsed.minute % 15 and (parsed.hour, parsed.minute) != (9, 25)):
            raise ValueError("时间不在 15 分钟边界")
        if row.get("day") is not None and str(row["day"]) != parsed.strftime("%Y%m%d"):
            raise ValueError("day 与 time 日期不一致")
    for field in ("open", "high", "low", "close", "volume"):
        value = row.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("K 线数值无效：" + field)
        if value < 0 or (field != "volume" and value == 0):
            raise ValueError("价格须为正数，成交量不能为负数")
    if row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"]):
        raise ValueError("K 线开高低收关系无效")
    for field in ("amount_wan", "amount"):
        value = row.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
            raise ValueError("成交额无效")
    return key


def merge_download(path, document, code, period, start, end, name=""):
    """Validate every incoming row before replacing a single owned JSON file."""
    if not isinstance(document, dict) or document.get("code") != code or document.get("period") != period:
        raise ValueError("上游股票代码或周期不一致")
    expected_source = "sohu" if period == "d" else "sina"
    if document.get("source") != expected_source:
        raise ValueError("更新数据源不匹配：日 K 使用搜狐，15 分钟使用新浪")
    rows = document.get("data")
    if not isinstance(rows, list):
        raise ValueError("上游缺少 data 数组")
    units = ("hand", "wan_yuan") if period == "d" else ("share", "yuan")
    if (document.get("volume_unit"), document.get("amount_unit")) != units:
        raise ValueError("上游成交量或成交额单位不匹配")
    incoming = {}
    for row in rows:
        key = row_key(row, period)
        if not start <= key[:10] <= end:
            raise ValueError("上游返回了请求日期范围外的数据")
        if key in incoming and incoming[key] != row:
            raise ValueError("上游同一时点存在冲突 K 线")
        incoming[key] = row
    if not incoming:
        return {"status": "empty", "rows": 0, "latest": None}
    existing, merged = {}, {}
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("code") != code or existing.get("period") != period or not isinstance(existing.get("data"), list):
            raise ValueError("已有更新文件无效，已保留原文件")
        for field in ("volume_unit", "amount_unit", "adjust", "source"):
            if existing.get(field) != document.get(field):
                raise ValueError("已有更新文件与上游数据口径不同，已保留原文件")
        merged = {row_key(row, period): row for row in existing["data"]}
    merged.update(incoming)
    output = {**existing, **document, "name": name or existing.get("name") or document.get("name") or code,
              "updated_at": now(), "data": [merged[key] for key in sorted(merged, reverse=True)]}
    atomic_json(path, output)
    return {"status": "updated", "rows": len(incoming), "latest": max(incoming)}


class KlineUpdateService:
    def __init__(self, settings, repository, fetcher=None):
        self.settings = settings
        self.repo = repository
        self.root = settings.kline_update_dir
        self.fetcher = fetcher or self._fetch
        self.lock = threading.RLock()
        self.jobs = {}
        self.loaded = False
        self.cancel_event = threading.Event()
        self.thread = None
        self.lease = None
        self.closed = False
        self._check_cache = None
        self.positions = PositionIndex(settings)
        self.index_thread = None
        self.index_cancel = threading.Event()
        self.indexing = {"status": "idle", "processed": 0, "total": 0, "message": "等待核验本地截止位置"}
        self._position_summary_cache = None
        self._catalog_snapshot = None
        self._worker = None
        if any((self.root / "transactions").glob("pair-*/journal.json")):
            self._acquire_lease()
            try:
                from .kline_sync import recover_transactions
                recover_transactions(self.root)
                self.repo.refresh()
            finally:
                self._release_lease()

    def _command(self):
        return [str(self.settings.kline_python), "-B", "-m", "app.kline_provider",
                "--project", str(self.settings.kline_project_dir)]

    @staticmethod
    def _process_options():
        options = {"cwd": str(PROJECT_ROOT), "stdin": subprocess.DEVNULL,
                   "encoding": "utf-8", "errors": "replace"}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        return options

    def check(self):
        if self._check_cache and time.monotonic() - self._check_cache[0] < 15:
            return copy.deepcopy(self._check_cache[1])
        try:
            result = subprocess.run(self._command() + ["--check"], capture_output=True,
                                    timeout=15, **self._process_options())
            if result.returncode:
                raise ValueError((result.stderr or result.stdout)[-1500:])
            checked = json.loads(result.stdout)
            if "dependencies" not in checked:
                raise ValueError("检查脚本未返回依赖状态")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            checked = {"project_available": False, "dependencies": {
                period: {"available": False, "message": "拉取环境不可用：" + str(exc)} for period in ("d", "15m")}}
        self._check_cache = time.monotonic(), checked
        return copy.deepcopy(checked)

    def config(self):
        checked = self.check()
        today = china_today()
        self._start_index(force=True)
        return {**checked, "project_dir": str(self.settings.kline_project_dir),
                "output_dirs": {period: str(self.root / period) for period in ("d", "15m")},
                "default_start": (today - timedelta(days=30)).isoformat(),
                "default_end": (today - timedelta(days=1)).isoformat(),
                "local_stock_count": len(self._catalog()), **self.positions_status(),
                "notes": ["日 K 使用搜狐；15 分钟使用新浪，按本地末日到今天估算需要的根数，最多请求 8000 根。",
                          "新浪只返回最近一段行情，实际根数与起止时间按返回显示；日期仅在本地筛选，不能任意补齐历史。",
                          "按日期合并到本地更新目录，原历史分段保留；完成后返回图表即可读取。",
                          "日 K 与 15 分钟分别从各自本地末日接续，保留一个末日重叠核验；完整核验后一起保存。",
                          "上海时间 15:30 前更新至上一工作日，之后更新至当天；节假日和停牌以实际返回的共同完整日期为准。",
                          "全部本地股票来自已有行情列表，不会自动发现新上市股票；新股票可输入代码更新。",
                          "更新会改变行情快照，已有模拟账户可能需要新建练习。"]}

    def _catalog(self, refresh=False):
        # /positions must not relist tens of thousands of history files on
        # every browser poll. Starting a job explicitly refreshes this list.
        with self.lock:
            cached = self._catalog_snapshot
            if cached and not refresh and time.monotonic() - cached[0] < 60:
                return cached[1]
        if refresh:
            self.repo.refresh()
        catalog = self.repo.catalog()
        with self.lock:
            self._catalog_snapshot = (time.monotonic(), catalog)
        return catalog

    def _start_index(self, force=False):
        with self.lock:
            if self.closed or (self.thread and self.thread.is_alive()) or (self.index_thread and self.index_thread.is_alive()):
                return
            if not force and self.indexing["status"] != "idle":
                return
            codes = [item["code"] for item in self._catalog(refresh=force)]
            self.index_cancel = threading.Event()
            self.indexing = {"status": "running", "processed": 0, "total": len(codes),
                             "message": "后台核验已有行情，首次需要扫描文件；不影响点击更新"}
            self.index_thread = threading.Thread(target=self._index_positions, args=(codes,),
                                                 daemon=True, name="kline-positions")
            self.index_thread.start()

    def _index_positions(self, codes):
        def progress(done, total, result):
            with self.lock:
                self.indexing.update(processed=done, total=total)
                self._position_summary_cache = None
        try:
            result = self.positions.index_all(codes, cancel=self.index_cancel, progress=progress)
            with self.lock:
                cancelled = result.get("cancelled")
                failed = result.get("failed", 0)
                self.indexing.update(status="idle" if cancelled else "failed" if failed else "completed",
                                     message="正在优先同步行情，截止位置随任务更新" if cancelled else
                                     "{} 只股票核验失败，更新结果将显示原因".format(failed) if failed else "本地截止位置已核验")
                self._position_summary_cache = None
        except Exception as exc:
            with self.lock:
                self.indexing.update(status="failed", message="截止位置核验失败：" + str(exc))

    def positions_status(self):
        self._start_index()
        codes = [item["code"] for item in self._catalog()]
        with self.lock:
            cached = self._position_summary_cache
            indexing = copy.deepcopy(self.indexing)
        if cached and time.monotonic() - cached[0] < 15 and cached[1] == len(codes):
            summary = cached[2]
        else:
            summary = self.positions.summary(codes, verify_files=False)
            with self.lock:
                self._position_summary_cache = (time.monotonic(), len(codes), summary)
        return {"positions": summary, "indexing": indexing, "sync_target": sync_target_date().isoformat()}

    def _load(self):
        if self.loaded:
            return
        self.loaded = True
        for path in sorted((self.root / "jobs").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or job.get("id") != path.stem:
                    continue
                if job.get("status") in ACTIVE:
                    job.update(status="interrupted", finished_at=now(), current_code=None,
                               message="上次服务已中断，可重试失败和未完成股票")
                self.jobs[job["id"]] = job
            except (OSError, ValueError):
                continue

    def _save(self, job):
        atomic_json(self.root / "jobs" / (job["id"] + ".json"), job)

    def _public(self, job, summary=False):
        result = copy.deepcopy(job)
        result.pop("codes", None)
        result.pop("names", None)
        if summary:
            result["results"] = result["results"][-30:]
        return result

    def list_jobs(self):
        with self.lock:
            self._load()
            return [self._public(job, summary=True) for job in sorted(self.jobs.values(), key=lambda j: j["created_at"], reverse=True)[:20]]

    def get(self, job_id):
        with self.lock:
            self._load()
            if job_id not in self.jobs:
                raise FileNotFoundError("更新任务不存在")
            return self._public(self.jobs[job_id])

    def _acquire_lease(self):
        self.root.mkdir(parents=True, exist_ok=True)
        stream = (self.root / ".update.lock").open("a+b")
        try:
            stream.seek(0, 2)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            raise UpdateConflict("另一个服务正在更新此目录，请等待其完成") from exc
        self.lease = stream

    def _release_lease(self):
        if self.lease:
            self.lease.close()
            self.lease = None

    def start(self, period, scope, codes, start, end):
        validate_request(period, scope, codes, start, end)
        with self.lock:
            self._load()
            if self.closed:
                raise UpdateConflict("服务正在停止")
            if self.thread and self.thread.is_alive():
                raise UpdateConflict("已有更新任务正在运行，请等待完成或先取消")
            checked = self.check()
            dependency = checked["dependencies"][period]
            if not checked["project_available"] or not dependency["available"]:
                raise ValueError(dependency["message"] or "拉取项目不可用")
            catalog = {item["code"]: item["name"] for item in self._catalog(refresh=True)}
            chosen = sorted(catalog) if scope == "all" else sorted(set(codes))
            if not chosen:
                raise ValueError("没有可更新的股票")
            self._acquire_lease()
            from .kline_sync import recover_transactions
            try:
                recover_transactions(self.root)
            except BaseException:
                self._release_lease()
                raise
            job = {"id": uuid.uuid4().hex, "period": period, "scope": scope, "codes": chosen,
                   "names": {code: catalog.get(code, "") for code in chosen}, "start": start, "end": end,
                   "status": "queued", "total": len(chosen), "processed": 0, "succeeded": 0,
                   "failed": 0, "empty": 0, "current_code": None, "created_at": now("microseconds"),
                   "finished_at": None, "message": "等待开始", "results": [], "logs": []}
            try:
                self._save(job)
                self.jobs[job["id"]] = job
                self.cancel_event = threading.Event()
                self.thread = threading.Thread(target=self._run, args=(job,), daemon=True, name="kline-update")
                self.thread.start()
            except Exception:
                self._release_lease()
                raise
            return self._public(job)

    def start_sync(self, scope="all", codes=None, target_date=None):
        target = str(target_date or sync_target_date().isoformat())
        codes = [] if codes is None else codes
        validate_request("d", scope, codes, target, target)
        with self.lock:
            self._load()
            if self.closed or (self.thread and self.thread.is_alive()):
                raise UpdateConflict("已有更新任务正在运行或服务正在停止")
            checked = self.check()
            for period in ("d", "15m"):
                dependency = checked["dependencies"][period]
                if not checked["project_available"] or not dependency["available"]:
                    raise ValueError(dependency["message"] or "双周期拉取环境不可用")
            catalog = {item["code"]: item["name"] for item in self._catalog(refresh=True)}
            chosen = sorted(catalog) if scope == "all" else sorted(set(codes))
            if not chosen:
                raise ValueError("没有可更新的本地股票，可在股票范围中指定代码")
            self._acquire_lease()
            try:
                from .kline_sync import recover_transactions
                recover_transactions(self.root)
                self.index_cancel.set()
                job = {"id": uuid.uuid4().hex, "mode": "sync", "period": "both",
                       "scope": scope, "codes": chosen, "names": {code: catalog.get(code, "") for code in chosen},
                       "start": None, "end": target, "target_date": target,
                       "bootstrap_start": (date.fromisoformat(target) - timedelta(days=30)).isoformat(),
                       "status": "queued", "total": len(chosen), "processed": 0,
                       "succeeded": 0, "failed": 0, "empty": 0, "current_code": None,
                       "current_period": None, "created_at": now("microseconds"), "finished_at": None,
                       "message": "等待从已有截止位置同步两个周期", "results": [], "logs": []}
                self._save(job)
                self.jobs[job["id"]] = job
                self.cancel_event = threading.Event()
                self.thread = threading.Thread(target=self._run, args=(job,), daemon=True, name="kline-sync")
                self.thread.start()
            except BaseException:
                self._release_lease()
                raise
            return self._public(job)

    def cancel(self, job_id):
        with self.lock:
            self.get(job_id)
            job = self.jobs[job_id]
            if job["status"] in ACTIVE:
                self.cancel_event.set()
                job.update(status="cancelling", message="正在停止拉取，已完成的股票保留")
                self._save(job)
            return self._public(job)

    def retry(self, job_id):
        with self.lock:
            self.get(job_id)
            job = self.jobs[job_id]
            if job["status"] in ACTIVE:
                raise UpdateConflict("请先等待当前任务结束")
            done = {item["code"] for item in job["results"] if item["status"] != "failed"}
            codes = [code for code in job["codes"] if code not in done]
            if not codes:
                raise ValueError("没有失败或未完成的股票；无数据股票可重新创建任务")
            if job.get("mode") == "sync":
                return self.start_sync("selected", codes, target_date=job["target_date"])
            return self.start(job["period"], "selected", codes, job["start"], job["end"])

    def _fetch(self, code, period, start, end, cancel):
        from .kline_worker import FetchWorker
        if self._worker is None:
            self._worker = FetchWorker(self._command(), self.root, self._process_options())
        return self._worker.fetch(code, period, start, end, cancel)

    def _download(self, job, code):
        cursor = date.fromisoformat(job["start"])
        final = date.fromisoformat(job["end"])
        document, rows = None, []
        # Small ranges bound provider response size and improve cancellation latency.
        days = 365 if job["period"] == "d" else (final - cursor).days + 1
        while cursor <= final:
            if self.cancel_event.is_set():
                raise UpdateCancelled()
            end = min(final, cursor + timedelta(days=days - 1))
            part = self.fetcher(code, job["period"], cursor.isoformat(), end.isoformat(), self.cancel_event)
            if not isinstance(part, dict) or not isinstance(part.get("data"), list):
                raise ValueError("拉取结果缺少 data 数组")
            if document is not None and any(part.get(field) != document.get(field) for field in
                                            ("code", "period", "source", "adjust", "volume_unit", "amount_unit")):
                raise ValueError("分段返回的数据口径不一致")
            for row in part["data"]:
                key = row_key(row, job["period"])
                if not cursor.isoformat() <= key[:10] <= end.isoformat():
                    raise ValueError("上游返回了分段范围外的数据")
            rows.extend(part["data"])
            document = part
            cursor = end + timedelta(days=1)
        document["data"] = rows
        return document

    def _run(self, job):
        try:
            with self.lock:
                job.update(status="running", message="正在拉取行情")
                self._save(job)
            for code in job["codes"]:
                if self.cancel_event.is_set():
                    break
                with self.lock:
                    job["current_code"] = code
                fatal = False
                try:
                    if job.get("mode") == "sync":
                        from .kline_sync import sync_one
                        result = sync_one(self, job, code)
                    else:
                        document = self._download(job, code)
                        if self.cancel_event.is_set():
                            break
                        result = merge_download(self.root / job["period"] / (code + "_kline.json"), document,
                                                code, job["period"], job["start"], job["end"], job["names"].get(code, ""))
                        if job["period"] == "15m" and isinstance(document.get("coverage"), dict):
                            result["coverage"] = document["coverage"]
                        if result["status"] == "updated":
                            self.repo.refresh(code)
                except UpdateCancelled:
                    break
                except Exception as exc:
                    result = {"status": "failed", "rows": 0, "latest": None, "error": str(exc)[-1500:]}
                    from .kline_sync import SyncRecoveryError
                    fatal = isinstance(exc, SyncRecoveryError)
                    if fatal:
                        job["recovery_failed"] = True
                    if job.get("mode") == "sync" and not fatal:
                        try:
                            snapshot = self.positions.snapshot(code)
                            result.update({key: snapshot.get(key) for key in ("daily_latest", "minute_latest", "synced_through")})
                        except Exception:
                            pass
                with self.lock:
                    if self._catalog_snapshot and code not in {item["code"] for item in self._catalog_snapshot[1]}:
                        self._catalog_snapshot = None
                        self._position_summary_cache = None
                    job["results"].append({"code": code, **result})
                    job["processed"] += 1
                    counter = {"updated": "succeeded", "empty": "empty", "failed": "failed"}[result["status"]]
                    job[counter] += 1
                    text = {"updated": "已更新", "empty": "已核验无新增" if job.get("mode") == "sync" else "所选范围无数据", "failed": "失败"}[result["status"]]
                    job["logs"] = (job["logs"] + [now() + " " + code + " " + text])[-100:]
                    self._save(job)
                if fatal:
                    break
                if self.cancel_event.is_set():
                    break
            with self.lock:
                status = "failed" if job.get("recovery_failed") else "cancelled" if self.cancel_event.is_set() else (
                    "failed" if job["failed"] == job["total"] else "partial" if job["failed"] else "completed")
                messages = {"cancelled": "任务已取消，已更新数据保留", "failed": "拉取失败，可重试失败股票",
                            "partial": "部分股票失败，可单独重试", "completed": "任务完成，请查看各股记录数及实际返回范围；已更新数据可在图表读取"}
                if job.get("mode") == "sync":
                    messages.update(completed="双周期核验完成，请查看各股共同截止日期；休市或停牌时可能无新增",
                                    partial="部分股票尚未完全同步，已保存共同完整部分，请查看结果并重试待续接项",
                                    failed="未能全部同步到目标，请查看各股共同截止位置和错误后重试")
                if job.get("recovery_failed"):
                    messages["failed"] = "同步事务恢复未完成，已停止任务；相关股票暂不可读取，请重启服务恢复"
                job.update(status=status, message=messages[status], current_code=None, current_period=None, finished_at=now())
                self._save(job)
        except Exception as exc:
            with self.lock:
                job.update(status="failed", message="更新任务异常：" + str(exc), current_code=None, finished_at=now())
                try:
                    self._save(job)
                except OSError:
                    pass
        finally:
            try:
                if self._worker:
                    self._worker.close()
            finally:
                self._worker = None
                with self.lock:
                    self._position_summary_cache = None
                    self._release_lease()

    def close(self):
        with self.lock:
            self.closed = True
            self.cancel_event.set()
            self.index_cancel.set()
        if self.thread:
            self.thread.join(timeout=12)
        if self.index_thread:
            self.index_thread.join(timeout=12)
        self.positions.close()
