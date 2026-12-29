"""Persist actual K-line coverage; never infer a cutoff from a folder name.

The first snapshot of a stock reads its market JSON files. Subsequent snapshots
stat those files and reuse per-file coverage in SQLite. summary() never reads
market JSON or initializes an unindexed stock. Its default verifies signatures;
verify_files=False serves a committed SQLite snapshot without blocking scans.
"""

import copy
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
import weakref
import zlib
from contextlib import closing, nullcontext
from datetime import date, datetime
from pathlib import Path

from .data import _decode, _number, validate_code


STANDARD_TIMES = (
    "09:45:00", "10:00:00", "10:15:00", "10:30:00",
    "10:45:00", "11:00:00", "11:15:00", "11:30:00",
    "13:15:00", "13:30:00", "13:45:00", "14:00:00",
    "14:15:00", "14:30:00", "14:45:00", "15:00:00",
)
STANDARD_BITS = {clock: 1 << index for index, clock in enumerate(STANDARD_TIMES)}
FULL_DAY_MASK = (1 << len(STANDARD_TIMES)) - 1
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SCHEMA_VERSION = 1
_INITIALIZATION_LOCKS = weakref.WeakValueDictionary()
_INITIALIZATION_GUARD = threading.Lock()


def _initialization_lock(path):
    """Share only database setup coordination across index instances."""
    key = os.path.normcase(str(path.resolve()))
    with _INITIALIZATION_GUARD:
        lock = _INITIALIZATION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INITIALIZATION_LOCKS[key] = lock
        return lock


class PositionIndexError(ValueError):
    """Coverage could not be read or safely persisted."""


class _SourceChanged(PositionIndexError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _iso_date(value):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise ValueError("日期请使用 YYYY-MM-DD")
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期无效")
    return value


def _valid_prices(row):
    # json.loads already produces int/float for almost every local record.
    # Decimal parsing is only needed for legacy numeric strings. Converting
    # numeric values to float retains Repository's rounding/overflow behavior.
    values = []
    for field in ("open", "high", "low", "close", "volume"):
        value = row.get(field)
        if type(value) in (int, float):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("非有限数值")
        else:
            number = _number(value, required=True)
        values.append(number)
    open_price, high, low, close, volume = values
    if min(open_price, high, low, close) <= 0 or volume < 0:
        raise ValueError("价格或成交量无效")
    if high < max(open_price, close, low) or low > min(open_price, close):
        raise ValueError("开高低收关系无效")


def _record_date(value):
    text = str(value).strip()
    if len(text) == 8 and text.isascii() and text.isdigit():
        text = text[:4] + "-" + text[4:6] + "-" + text[6:]
    return _iso_date(text)


def _minute_time(row):
    stamp = row.get("time")
    if not isinstance(stamp, str) or not _STAMP.fullmatch(stamp):
        raise ValueError("15 分钟 K 线缺少完整时间")
    parsed = datetime.fromisoformat(stamp)
    if parsed.second or (parsed.minute % 15 and (parsed.hour, parsed.minute) != (9, 25)):
        raise ValueError("时间不在 15 分钟边界")
    day = stamp[:10]
    raw_day = row.get("day")
    if raw_day is not None:
        # stamp was already calendar-validated above; equality with either of
        # the accepted date spellings avoids parsing the same date twice.
        text = str(raw_day).strip()
        if text != day and text != day.replace("-", ""):
            raise ValueError("day 与 time 不一致")
    return stamp


def _file_signature(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return {"path": str(path), "mtime_ns": None, "size": None}
    if not stat.S_ISREG(info.st_mode):
        raise PositionIndexError("K 线路径不是普通文件：" + str(path))
    return {"path": str(path), "mtime_ns": info.st_mtime_ns, "size": info.st_size}


def _scan_file(path, period, code, signature):
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise _SourceChanged("读取时源文件已删除：" + str(path)) from exc
    if _file_signature(path) != signature:
        raise _SourceChanged("读取时源文件发生变化：" + str(path))
    try:
        document = json.loads(_decode(raw))
        if not isinstance(document, dict) or not isinstance(document.get("data"), list):
            raise ValueError("缺少 data 数组")
        if document.get("code") is not None and str(document["code"]).zfill(6) != code:
            raise ValueError("股票代码与文件名不一致")
        if period == "15m":
            if document.get("period") != "15m":
                raise ValueError("分钟文件 period 不是 15m")
            if document.get("volume_unit") not in ("share", "hand") or document.get("amount_unit") != "yuan":
                raise ValueError("分钟文件成交量或成交额单位无效")
        elif document.get("period", "d") != "d":
            raise ValueError("日 K 文件 period 不是 d")
    except (ValueError, TypeError) as exc:
        raise PositionIndexError("无法索引 K 线文件 {}：{}".format(path, exc)) from exc
    days, minutes, invalid = set(), {}, 0
    for row in document["data"]:
        try:
            if not isinstance(row, dict):
                raise ValueError("记录不是对象")
            _valid_prices(row)
            if period == "d":
                days.add(_record_date(row.get("day", row.get("date", ""))))
            else:
                stamp = _minute_time(row)
                day = stamp[:10]
                mask, latest = minutes.get(day, (0, ""))
                minutes[day] = [mask | STANDARD_BITS.get(stamp[11:], 0), max(latest, stamp)]
        except (ValueError, TypeError, OverflowError):
            invalid += 1
    return {"days": sorted(days), "minutes": minutes, "invalid_rows": invalid}


def _cached_payload(raw):
    """Treat a broken cache entry as a miss, so it cannot invent a cutoff."""
    try:
        if isinstance(raw, bytes):
            raw = zlib.decompress(raw).decode("utf-8")
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value["days"], list) or not isinstance(value["minutes"], dict):
            return None
        for day in value["days"]:
            _iso_date(day)
        for day, pair in value["minutes"].items():
            _iso_date(day)
            if not isinstance(pair, list) or len(pair) != 2:
                return None
            mask, latest = pair
            if isinstance(mask, bool) or not isinstance(mask, int) or not 0 <= mask <= FULL_DAY_MASK:
                return None
            if not isinstance(latest, str) or not _STAMP.fullmatch(latest) or latest[:10] != day:
                return None
            datetime.fromisoformat(latest)
        return value
    except (ValueError, TypeError, KeyError, UnicodeError, zlib.error):
        return None


def _cached_snapshot(raw, code):
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("code") != code or not isinstance(value["signatures"], dict):
            return None
        for field in ("daily_latest", "minute_complete_date", "synced_through"):
            if value[field] is not None:
                _iso_date(value[field])
        latest = value["minute_latest"]
        if latest is not None:
            if not isinstance(latest, str) or not _STAMP.fullmatch(latest):
                return None
            datetime.fromisoformat(latest)
        return value
    except (ValueError, TypeError, KeyError):
        return None


def _aggregate(payloads):
    days, minutes = set(), {}
    for payload in payloads:
        days.update(payload["days"])
        for day, (mask, latest) in payload["minutes"].items():
            prior_mask, prior_latest = minutes.get(day, (0, ""))
            minutes[day] = (prior_mask | mask, max(prior_latest, latest))
    return days, minutes


class PositionIndex:
    """Thread-safe, rebuildable coverage cache, stored outside source files."""

    def __init__(self, settings):
        self.settings = settings
        self.path = Path(settings.kline_update_dir) / "positions.sqlite3"
        self._lock = threading.RLock()
        self._initialization_lock = _initialization_lock(self.path)
        self._directory_key = None
        self._directories = None

    def _initialize(self, connection):
        # A journal-mode transition needs an exclusive SQLite lock. Two index
        # instances creating the same file must not attempt it simultaneously.
        # This lock is never taken by read-only summary/coverage connections.
        with self._initialization_lock:
            connection.execute("PRAGMA busy_timeout=1000")
            try:
                for attempt in range(5):
                    try:
                        version = connection.execute("PRAGMA user_version").fetchone()[0]
                        if version not in (0, _SCHEMA_VERSION):
                            raise PositionIndexError("K 线位置索引版本不兼容")
                        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
                        if mode.lower() != "wal":
                            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                            if mode.lower() != "wal":
                                raise PositionIndexError("无法启用 K 线位置索引的并发读取")
                        if version == 0:
                            # Publish tables and their version together so a
                            # concurrent reader sees no partially built schema.
                            with connection:
                                connection.execute("BEGIN IMMEDIATE")
                                connection.execute("""CREATE TABLE IF NOT EXISTS file_positions (
                                    path TEXT NOT NULL, period TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
                                    size INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (path, period)
                                )""")
                                connection.execute("""CREATE TABLE IF NOT EXISTS stock_positions (
                                    code TEXT PRIMARY KEY, snapshot TEXT NOT NULL
                                )""")
                                connection.execute("PRAGMA user_version=" + str(_SCHEMA_VERSION))
                        return
                    except sqlite3.OperationalError as exc:
                        connection.rollback()
                        # The per-path lock covers this process. A different
                        # process may still briefly hold the transition lock.
                        locked = any(word in str(exc).lower() for word in ("locked", "busy"))
                        if not locked or attempt == 4:
                            raise
                        time.sleep(0.025 * (2 ** attempt))
            finally:
                connection.execute("PRAGMA busy_timeout=30000")

    def _connect(self, create=True):
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(self.path), timeout=30)
        else:
            if not self.path.is_file():
                return None
            connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            if create:
                self._initialize(connection)
            else:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, _SCHEMA_VERSION):
                    raise PositionIndexError("K 线位置索引版本不兼容")
                if version != _SCHEMA_VERSION:
                    connection.close()
                    return None
        except BaseException:
            connection.close()
            raise
        return connection

    def _signatures(self, code):
        directory_key = (
            tuple(str(path) for path in self.settings.all_history_dirs),
            tuple(str(path) for path in self.settings.all_history_15m_dirs),
        )
        if directory_key != self._directory_key:
            # Resolve configured directories once, not 15 times per stock on
            # every summary. Still notice an intentional configuration change.
            self._directories = {
                period: tuple(dict.fromkeys(Path(path).resolve() for path in paths))
                for period, paths in zip(("d", "15m"), directory_key)
            }
            self._directory_key = directory_key
        result = {}
        for period, directories in self._directories.items():
            # Keep configured order and include missing candidates to detect a
            # newly created update file as well as an externally deleted file.
            result[period] = [_file_signature(directory / (code + "_kline.json")) for directory in directories]
        return result

    def _snapshot(self, connection, code):
        signatures = self._signatures(code)
        saved = connection.execute("SELECT snapshot FROM stock_positions WHERE code=?", (code,)).fetchone()
        if saved:
            previous = _cached_snapshot(saved[0], code)
            if previous is not None and previous["signatures"] == signatures:
                return previous
        payloads, updates, absent = [], [], []
        for period, files in signatures.items():
            for signature in files:
                path = signature["path"]
                if signature["mtime_ns"] is None:
                    absent.append((path, period))
                    continue
                stored = connection.execute(
                    "SELECT mtime_ns,size,payload FROM file_positions WHERE path=? AND period=?", (path, period)
                ).fetchone()
                payload = None
                if stored and tuple(stored[:2]) == (signature["mtime_ns"], signature["size"]):
                    payload = _cached_payload(stored[2])
                if payload is None:
                    payload = _scan_file(Path(path), period, code, signature)
                    packed = zlib.compress(_json(payload).encode("utf-8"), level=1)
                    updates.append((path, period, signature["mtime_ns"], signature["size"], packed))
                payloads.append(payload)
        if self._signatures(code) != signatures:
            raise _SourceChanged("索引时股票源文件发生变化：" + code)
        daily, minute = _aggregate(payloads)
        complete = {day for day, (mask, _) in minute.items() if mask == FULL_DAY_MASK}
        result = {
            "code": code, "daily_latest": max(daily, default=None),
            "minute_latest": max((latest for _, latest in minute.values()), default=None),
            "minute_complete_date": max(complete, default=None),
            "synced_through": max(daily & complete, default=None), "signatures": signatures,
        }
        # Publish only after SQLite commits. A disk/full/permission error must
        # propagate, never return an in-memory position as if it were saved.
        with connection:
            connection.executemany("DELETE FROM file_positions WHERE path=? AND period=?", absent)
            connection.executemany(
                "INSERT OR REPLACE INTO file_positions(path,period,mtime_ns,size,payload) VALUES(?,?,?,?,?)", updates
            )
            connection.execute("INSERT OR REPLACE INTO stock_positions(code,snapshot) VALUES(?,?)", (code, _json(result)))
        return result

    def snapshot(self, code):
        validate_code(code)
        with self._lock:
            try:
                with closing(self._connect()) as connection:
                    for attempt in range(3):
                        try:
                            return copy.deepcopy(self._snapshot(connection, code))
                        except _SourceChanged:
                            if attempt == 2:
                                raise
            except (OSError, sqlite3.Error) as exc:
                raise PositionIndexError("无法读取或保存 K 线位置索引：" + str(exc)) from exc

    def coverage(self, code, start, end):
        """Return validated date/slot coverage, merging cached source fragments.

        snapshot() first refreshes changed files. With a warm index this method
        only stats source files and reads the small coverage entries in SQLite.
        """
        _iso_date(start)
        _iso_date(end)
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        with self._lock:
            current = self.snapshot(code)
            try:
                connection = self._connect(create=False)
                if connection is None:
                    raise PositionIndexError("股票位置缓存已删除，请重新读取：" + code)
                with closing(connection):
                    payloads = []
                    for period, files in current["signatures"].items():
                        for signature in files:
                            if signature["mtime_ns"] is None:
                                continue
                            stored = connection.execute(
                                "SELECT mtime_ns,size,payload FROM file_positions WHERE path=? AND period=?",
                                (signature["path"], period),
                            ).fetchone()
                            payload = _cached_payload(stored[2]) if stored else None
                            if not stored or tuple(stored[:2]) != (signature["mtime_ns"], signature["size"]) or payload is None:
                                raise PositionIndexError("股票位置缓存已变化，请重新读取：" + code)
                            payloads.append(payload)
                if self._signatures(code) != current["signatures"]:
                    raise _SourceChanged("读取覆盖范围时源文件发生变化，请重新读取：" + code)
                daily, minute = _aggregate(payloads)
                return {"daily_dates": sorted(day for day in daily if start <= day <= end),
                        "minute_masks": {day: minute[day][0] for day in sorted(minute) if start <= day <= end}}
            except (OSError, sqlite3.Error) as exc:
                raise PositionIndexError("无法读取 K 线覆盖索引：" + str(exc)) from exc

    def summary(self, codes, verify_files=True):
        """Aggregate verified positions or a clearly marked cached snapshot.

        Cached summaries deliberately do not acquire the indexing lock or stat
        market files. Every single-stock snapshot still verifies file signatures
        before it can guide a download or commit.
        """
        codes = {validate_code(code) for code in codes}
        result = {"indexed": 0, "total": len(codes), "daily_min": None, "daily_max": None,
                  "minute_min": None, "minute_max": None, "synced_min": None, "synced_max": None,
                  "unsynced": len(codes)}
        if not verify_files:
            result["cached"] = True
        if not codes:
            return result
        with self._lock if verify_files else nullcontext():
            try:
                connection = self._connect(create=False)
                if connection is None:
                    return result
                with closing(connection):
                    # A single SELECT/fetchall observes one committed database
                    # version, even if an index writer commits during decoding.
                    # Avoid batching IN queries, which can mix old and new rows.
                    rows = connection.execute("SELECT code,snapshot FROM stock_positions").fetchall()
                snapshots = []
                for code, raw in rows:
                    if code not in codes:
                        continue
                    cached = _cached_snapshot(raw, code)
                    if cached is None:
                        continue
                    if verify_files:
                        try:
                            if cached["signatures"] != self._signatures(code):
                                continue
                        except (OSError, ValueError):
                            continue
                    snapshots.append(cached)
                result["indexed"] = len(snapshots)
                for prefix, field in (("daily", "daily_latest"), ("minute", "minute_latest"), ("synced", "synced_through")):
                    values = [item[field] for item in snapshots if item[field] is not None]
                    result[prefix + "_min"] = min(values, default=None)
                    result[prefix + "_max"] = max(values, default=None)
                result["unsynced"] -= sum(bool(item["synced_through"]) and item["daily_latest"] == item["minute_complete_date"] for item in snapshots)
                return result
            except (OSError, sqlite3.Error) as exc:
                raise PositionIndexError("无法读取 K 线位置概览：" + str(exc)) from exc

    def index_all(self, codes, cancel=None, progress=None):
        """Initialize incrementally; progress(done, total, snapshot_or_error).

        cancel may be a threading.Event or a callable returning a bool.
        Each completed stock is committed, so cancellation is resumable.
        """
        codes = sorted({validate_code(code) for code in codes})
        result = {"total": len(codes), "processed": 0, "indexed": 0, "failed": 0,
                  "cancelled": False, "errors": []}
        for code in codes:
            if cancel is not None and (cancel.is_set() if hasattr(cancel, "is_set") else cancel()):
                result["cancelled"] = True
                break
            try:
                position = self.snapshot(code)
                result["indexed"] += 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                position = {"code": code, "error": str(exc)}
                result["failed"] += 1
                result["errors"].append(position)
            result["processed"] += 1
            if progress is not None:
                progress(result["processed"], result["total"], copy.deepcopy(position))
        return result

    def close(self):
        """Connections are scoped to each operation; no persistent handle."""
        with self._lock:
            pass
