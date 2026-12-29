"""Read historical JSON and selected ZIP members without modifying source files."""
import bisect
import copy
import csv
import io
import json
import math
import os
import re
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath

from .config import Settings


_CODE = re.compile(r"^[0-9]{6}$")
_HISTORY_FILE = re.compile(r"^([0-9]{6})_kline\.json$", re.I)
_ZIP_DATE = re.compile(r"^([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})\.zip$", re.I)
_NAME = re.compile(r'"name"\s*:\s*("(?:[^"\\]|\\.)*")')
_UNITS_WARNING = "分时均价和成交额按成交价 × 手数估算；1 手按 100 股计算。"


def validate_code(code):
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        raise ValueError("股票代码必须是 6 位数字")
    return code


def validate_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("日期必须是 YYYY-MM-DD 格式")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("交易日期无效：" + value) from exc
    return value


def _date(value):
    text = str(value).strip()
    if re.fullmatch(r"[0-9]{8}", text):
        text = text[:4] + "-" + text[4:6] + "-" + text[6:]
    return validate_date(text)


def _number(value, required=False, multiplier=1):
    if isinstance(value, bool) or value is None:
        if required:
            raise ValueError("缺少数值")
        return None
    try:
        decimal = Decimal(str(value).strip().replace(",", "").rstrip("%")) * multiplier
        result = float(decimal)
        if not decimal.is_finite() or not math.isfinite(result):
            raise ValueError("非有限数值")
        return result
    except (InvalidOperation, ValueError, OverflowError):
        if required:
            raise ValueError("无效数值：" + str(value))
        return None


def _signature(path):
    try:
        stat = path.stat()
        return (str(path), stat.st_size, stat.st_mtime_ns)
    except OSError:
        return (str(path), -1, -1)


def _decode(raw):
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError("文件编码不是可识别的 UTF-8 或 GBK")


class Repository:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.RLock()
        self._daily_cache = OrderedDict()
        self._intraday_cache = OrderedDict()
        self._tick_cache = OrderedDict()
        self._stock_index = None
        self._stock_checked = float("-inf")
        self._zip_index = None
        self._zip_checked = float("-inf")

    def _cached(self, cache, key):
        if key not in cache:
            return None
        cache.move_to_end(key)
        return copy.deepcopy(cache[key])

    def _store(self, cache, key, result, capacity):
        cache[key] = copy.deepcopy(result)
        cache.move_to_end(key)
        while len(cache) > capacity:
            cache.popitem(last=False)
        return result

    def _stocks(self):
        now = time.monotonic()
        if self._stock_index is not None and now - self._stock_checked < self.settings.index_refresh_seconds:
            return self._stock_index
        cache_path = self.settings.cache_dir / "stocks-index-v1.json"
        old = {}
        if self._stock_index is not None:
            old = self._stock_index
        else:
            try:
                document = json.loads(cache_path.read_text(encoding="utf-8"))
                if document.get("version") == 1 and isinstance(document.get("stocks"), dict):
                    old = document["stocks"]
            except (OSError, ValueError, AttributeError):
                pass
        # Only list filenames; each stock's name needs at most 1 KiB from its
        # highest priority source. Never read complete daily JSON for search.
        sources = {}
        # Daily metadata takes precedence for stocks available in both sources.
        for directory in self.settings.all_history_15m_dirs + self.settings.all_history_dirs:
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        match = _HISTORY_FILE.fullmatch(entry.name)
                        if match and entry.is_file():
                            sources[match.group(1)] = Path(entry.path)
            except OSError:
                continue
        index = {}
        for code, path in sources.items():
            signature = list(_signature(path))
            previous = old.get(code)
            if isinstance(previous, dict) and previous.get("signature") == signature and isinstance(previous.get("name"), str):
                index[code] = previous
                continue
            name = code
            try:
                with path.open("rb") as source:
                    prefix = source.read(1024)
                # The last multibyte character may be cut by the bounded read.
                text = prefix.decode("utf-8-sig", errors="ignore")
                match = _NAME.search(text)
                if match:
                    name = str(json.loads(match.group(1)))
            except (OSError, ValueError):
                pass
            index[code] = {"code": code, "name": name, "signature": signature}
        self._stock_index = index
        self._stock_checked = now
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"version": 1, "stocks": index}, ensure_ascii=False), encoding="utf-8")
            temporary.replace(cache_path)
        except OSError:
            # A read-only/full cache location must not prevent viewing data.
            pass
        return index

    def catalog(self):
        """Complete local stock universe, independent of search result limits."""
        with self._lock:
            records = self._stocks()
            return [{"code": code, "name": records[code]["name"]} for code in sorted(records)]

    def refresh(self, code=None):
        """Make newly downloaded symbols visible on the next request."""
        with self._lock:
            # Existing stocks keep their catalog metadata. New symbols still
            # invalidate the catalog; per-stock data caches use file signatures.
            if code is None or self._stock_index is None or code not in self._stock_index:
                self._stock_checked = float("-inf")
            for cache in (self._daily_cache, self._intraday_cache):
                if code is None:
                    cache.clear()
                else:
                    for key in list(cache):
                        if key[0] == code:
                            del cache[key]

    def _check_update_transaction(self, code):
        # A failed file replacement must not expose one half of a pair. Normal
        # readers sharing this repository wait on _lock until commit completes.
        for path in (self.settings.kline_update_dir / "transactions").glob("pair-*/journal.json"):
            try:
                journal = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                raise ValueError("行情同步事务待恢复，请重启本地服务") from exc
            if journal.get("code") == code and journal.get("phase") not in ("committed", "rolled_back"):
                raise ValueError("该股票的双周期同步事务待恢复，请重启本地服务")

    def stocks(self, query="", limit=50):
        if not isinstance(query, str):
            raise ValueError("搜索内容必须是字符串")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("搜索数量必须是 1 至 1000")
        query = query.strip().casefold()
        with self._lock:
            records = self._stocks()
            return [{"code": code, "name": records[code]["name"]} for code in sorted(records)
                    if query in code or query in records[code]["name"].casefold()][:limit]

    def daily(self, code):
        validate_code(code)
        with self._lock:
            self._check_update_transaction(code)
            paths = [directory / (code + "_kline.json") for directory in self.settings.all_history_dirs]
            paths = [path for path in paths if path.is_file()]
            if not paths:
                raise FileNotFoundError("未找到股票 " + code + " 的日 K 数据")
            key = (code, tuple(_signature(path) for path in paths))
            cached = self._cached(self._daily_cache, key)
            if cached is not None:
                return cached
            merged, sources, warnings = {}, {}, []
            name = code
            for path in paths:
                try:
                    document = json.loads(_decode(path.read_bytes()))
                    if not isinstance(document, dict) or not isinstance(document.get("data"), list):
                        raise ValueError("缺少 data 数组")
                    if document.get("code") is not None and str(document["code"]).zfill(6) != code:
                        raise ValueError("文件内股票代码与文件名不一致")
                except (OSError, ValueError) as exc:
                    warnings.append("忽略无法读取的日 K 文件 " + str(path) + "：" + str(exc))
                    continue
                if isinstance(document.get("name"), str) and document["name"].strip():
                    name = document["name"].strip()
                bad, examples = 0, []
                optional_bad = 0
                for line, raw in enumerate(document["data"], 1):
                    try:
                        if not isinstance(raw, dict):
                            raise ValueError("记录不是对象")
                        day = _date(raw.get("day", raw.get("date", "")))
                        row = {"date": day}
                        for field in ("open", "high", "low", "close", "volume"):
                            row[field] = _number(raw.get(field), required=True)
                        if any(row[field] <= 0 for field in ("open", "high", "low", "close")) or row["volume"] < 0:
                            raise ValueError("价格必须为正数，成交量不能为负数")
                        if row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"]):
                            raise ValueError("开高低收关系无效")
                        row["amount"] = _number(raw.get("amount_wan"), multiplier=10000) if "amount_wan" in raw else _number(raw.get("amount"))
                        if row["amount"] is not None and row["amount"] < 0:
                            row["amount"] = None
                        for field in ("change", "change_pct", "turnover_pct"):
                            row[field] = _number(raw.get(field))
                        if row["amount"] is None:
                            optional_bad += 1
                    except (ValueError, TypeError) as exc:
                        bad += 1
                        if len(examples) < 3:
                            examples.append("第 " + str(line) + " 条：" + str(exc))
                        continue
                    if day in merged and merged[day] != row:
                        warnings.append(day + " 日 K 数据冲突，采用后配置目录 " + str(path) + "；另一来源 " + sources[day])
                    merged[day], sources[day] = row, str(path)
                if bad:
                    warnings.append(path.name + " 跳过 " + str(bad) + " 条非法日 K（" + "；".join(examples) + "）")
                if optional_bad:
                    warnings.append(path.name + " 有 " + str(optional_bad) + " 条成交额缺失或无效，显示为空")
            if not merged:
                raise ValueError("股票 " + code + " 没有可用的日 K 记录。" + "；".join(warnings[:3]))
            result = {"code": code, "name": name, "rows": [merged[day] for day in sorted(merged)], "warnings": warnings}
            return self._store(self._daily_cache, key, result, self.settings.daily_cache_size)

    def neighbors(self, code):
        """Adjacent codes in the entire local catalogue, without search limits."""
        validate_code(code)
        with self._lock:
            records = self._stocks()
            codes = sorted(records)
            position = bisect.bisect_left(codes, code)
            found = position < len(codes) and codes[position] == code
            def stock(index):
                if not 0 <= index < len(codes):
                    return None
                current = codes[index]
                return {"code": current, "name": records[current]["name"]}
            return {"previous": stock(position - 1), "next": stock(position + 1 if found else position),
                    "index": position + 1 if found else None, "total": len(codes)}

    def klines(self, code, period="d"):
        if period == "d":
            result = self.daily(code)
            result.update(period="d", price_basis="源数据价格 · 复权口径未确认")
            return result
        if period != "15m":
            raise ValueError("K 线周期仅支持 d 或 15m")
        return self.intraday(code)

    def intraday(self, code):
        """Read source-labelled 15-minute bars; never collapse bars by day."""
        validate_code(code)
        with self._lock:
            self._check_update_transaction(code)
            paths = [directory / (code + "_kline.json") for directory in self.settings.all_history_15m_dirs]
            paths = [path for path in paths if path.is_file()]
            if not paths:
                raise FileNotFoundError("未找到股票 " + code + " 的 15 分钟 K 线数据")
            key = (code, tuple(_signature(path) for path in paths))
            cached = self._cached(self._intraday_cache, key)
            if cached is not None:
                return cached
            merged, sources, warnings, adjustments = {}, {}, [], set()
            name, auction = code, False
            for path in paths:
                try:
                    document = json.loads(_decode(path.read_bytes()))
                    if not isinstance(document, dict) or not isinstance(document.get("data"), list):
                        raise ValueError("缺少 data 数组")
                    if document.get("period") != "15m":
                        raise ValueError("文件 period 不是 15m")
                    if document.get("code") is not None and str(document["code"]).zfill(6) != code:
                        raise ValueError("文件内股票代码与文件名不一致")
                    unit = document.get("volume_unit")
                    if unit not in ("share", "hand"):
                        raise ValueError("未知成交量单位，无法转换为手")
                    amount_unit = document.get("amount_unit")
                    if amount_unit != "yuan":
                        raise ValueError("未知成交额单位，预期 yuan")
                except (OSError, ValueError) as exc:
                    warnings.append("忽略无法读取的 15 分钟文件 " + str(path) + "：" + str(exc))
                    continue
                if isinstance(document.get("name"), str) and document["name"].strip():
                    name = document["name"].strip()
                adjustment = document.get("adjust")
                adjustments.add(adjustment if isinstance(adjustment, str) else "unknown")
                auction = auction or bool(document.get("auction_bar"))
                bad, examples = 0, []
                for line, raw in enumerate(document["data"], 1):
                    try:
                        if not isinstance(raw, dict):
                            raise ValueError("记录不是对象")
                        stamp = raw.get("time")
                        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", stamp):
                            raise ValueError("缺少完整时间 YYYY-MM-DD HH:MM:SS")
                        moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
                        day = moment.strftime("%Y-%m-%d")
                        if raw.get("day") is not None and _date(raw["day"]) != day:
                            raise ValueError("day 与 time 日期不一致")
                        is_auction_0925 = (moment.hour, moment.minute, moment.second) == (9, 25, 0)
                        if (moment.minute % 15 or moment.second) and not is_auction_0925:
                            raise ValueError("时间不在 15 分钟边界")
                        row = {"date": day, "time": stamp}
                        for field in ("open", "high", "low", "close"):
                            row[field] = _number(raw.get(field), required=True)
                        multiplier = Decimal("0.01") if unit == "share" else 1
                        row["volume"] = _number(raw.get("volume"), required=True, multiplier=multiplier)
                        if any(row[field] <= 0 for field in ("open", "high", "low", "close")) or row["volume"] < 0:
                            raise ValueError("价格必须为正数，成交量不能为负数")
                        if row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"]):
                            raise ValueError("开高低收关系无效")
                        row["amount"] = _number(raw.get("amount"))
                        if row["amount"] is not None and row["amount"] < 0:
                            row["amount"] = None
                        row["source"] = str(raw.get("source") or document.get("source") or "unknown")
                        row["turnover_pct"] = None
                    except (ValueError, TypeError) as exc:
                        bad += 1
                        if len(examples) < 3:
                            examples.append("第 " + str(line) + " 条：" + str(exc))
                        continue
                    if stamp in merged and merged[stamp] != row:
                        warnings.append(stamp + " 15 分钟数据冲突，采用后配置目录 " + str(path) + "；另一来源 " + sources[stamp])
                    merged[stamp], sources[stamp] = row, str(path)
                    auction = auction or is_auction_0925
                if bad:
                    warnings.append(path.name + " 跳过 " + str(bad) + " 条非法 15 分钟 K 线（" + "；".join(examples) + "）")
            if not merged:
                raise ValueError("股票 " + code + " 没有可用的 15 分钟 K 线。" + "；".join(warnings[:3]))
            rows = [merged[stamp] for stamp in sorted(merged)]
            previous = None
            for row in rows:
                current = Decimal(str(row["close"]))
                row["change"] = float(current - previous) if previous is not None else None
                row["change_pct"] = float((current - previous) / previous * 100) if previous is not None else None
                previous = current
            missing_amount = sum(row["amount"] is None for row in rows)
            if missing_amount:
                warnings.append(str(missing_amount) + " 根 15 分钟 K 线缺少有效成交额，显示为空。")
            if auction:
                warnings.append("保留源时间标签；09:25、09:30 可能为集合竞价 K 线，未补造缺失时段。")
            price_basis = "不复权" if adjustments == {"none"} else "源数据价格 · 复权口径未确认"
            if len(adjustments) > 1:
                warnings.append("15 分钟文件的复权标识不一致，按源数据展示，请留意跨段指标。")
            result = {"code": code, "name": name, "period": "15m", "rows": rows,
                      "warnings": warnings, "price_basis": price_basis}
            return self._store(self._intraday_cache, key, result, self.settings.daily_cache_size)

    def _zip_dates(self, force=False):
        now = time.monotonic()
        if not force and self._zip_index is not None and now - self._zip_checked < self.settings.index_refresh_seconds:
            return self._zip_index
        index = {}
        if self.settings.tick_root.is_dir():
            for directory, _, files in os.walk(self.settings.tick_root):
                for filename in files:
                    match = _ZIP_DATE.fullmatch(filename)
                    if not match:
                        continue
                    try:
                        day = _date(match.group(1))
                    except ValueError:
                        continue
                    index.setdefault(day, []).append(Path(directory) / filename)
        for paths in index.values():
            paths.sort(key=str)
        self._zip_index, self._zip_checked = index, now
        return index

    def replay_dates(self, code):
        validate_code(code)
        with self._lock:
            dates = sorted(self._zip_dates())
            warnings = ["日期为成交 ZIP 候选日期；载入回放时确认该股票是否有成交记录。"]
            if not dates:
                warnings.append("成交目录中未找到按日期命名的 ZIP 文件")
            return {"dates": dates, "verified": False, "warnings": warnings}

    def ticks(self, code, date):
        validate_code(code)
        validate_date(date)
        with self._lock:
            paths = self._zip_dates().get(date, [])
            if not paths or any(not path.is_file() for path in paths):
                paths = self._zip_dates(force=True).get(date, [])
            if not paths:
                raise FileNotFoundError(date + " 没有成交 ZIP 数据")
            key = (code, date, tuple(_signature(path) for path in paths))
            cached = self._cached(self._tick_cache, key)
            if cached is not None:
                return cached
            warnings, errors = [_UNITS_WARNING], []
            if len(paths) > 1:
                warnings.append("该日存在多个 ZIP，按路径排序优先读取最后一个包含所选股票的文件。")
            selected = None
            for path in reversed(paths):
                try:
                    with zipfile.ZipFile(path) as archive:
                        members = [info for info in archive.infolist() if not info.is_dir() and PurePosixPath(info.filename.replace("\\", "/")).name.lower() == code + ".csv"]
                        if not members:
                            continue
                        if len(members) > 1:
                            warnings.append("ZIP 内存在同名股票成员，采用最后一个成员：" + members[-1].filename)
                        member = members[-1]
                        if member.file_size > 128 * 1024 * 1024:
                            raise ValueError("单股票 CSV 超过 128 MiB，无法载入")
                        raw = archive.read(member)
                    selected = (path, member.filename, raw)
                    break
                except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as exc:
                    errors.append(str(path) + "：" + str(exc))
            if selected is None:
                if errors:
                    raise ValueError("无法读取成交 ZIP：" + "；".join(errors))
                raise FileNotFoundError(date + " 的成交 ZIP 中没有股票 " + code + " 的 CSV")
            path, member, raw = selected
            warnings.extend(errors)
            records, diagnostics = self._parse_ticks(raw, date)
            warnings.extend(diagnostics)
            if not records:
                raise ValueError(date + " 股票 " + code + " 的成交 CSV 没有有效记录。" + "；".join(diagnostics))
            result = {"ticks": records, "warnings": warnings, "source": str(path) + "!" + member}
            return self._store(self._tick_cache, key, result, self.settings.tick_cache_size)

    @staticmethod
    def _parse_ticks(raw, date):
        text = _decode(raw)
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if not reader.fieldnames:
            raise ValueError("成交 CSV 为空或缺少表头")
        reader.fieldnames = [field.strip().lstrip("\ufeff") for field in reader.fieldnames]
        required = {"时间", "成交价", "手数", "买卖方向"}
        if not required.issubset(reader.fieldnames):
            raise ValueError("成交 CSV 缺少字段：" + "、".join(sorted(required - set(reader.fieldnames))))
        result, examples, bad, unknown = [], [], 0, 0
        directions = {"买盘": "buy", "买": "buy", "B": "buy", "buy": "buy", "卖盘": "sell", "卖": "sell", "S": "sell", "sell": "sell", "中性盘": "neutral", "中性": "neutral", "--": "neutral", "neutral": "neutral", "": "neutral"}
        try:
            for sequence, row in enumerate(reader):
                try:
                    value = (row.get("时间") or "").strip()
                    match = re.fullmatch(r"(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{2}):(\d{2}):(\d{2})", value)
                    if not match:
                        raise ValueError("时间格式无效")
                    if match.group(1) and match.group(1) != date:
                        raise ValueError("记录日期与 ZIP 日期不一致")
                    hour, minute, second = map(int, match.group(2, 3, 4))
                    if hour > 23 or minute > 59 or second > 59:
                        raise ValueError("时间超出范围")
                    price, volume = _number(row.get("成交价"), True), _number(row.get("手数"), True)
                    if price <= 0 or volume < 0:
                        raise ValueError("价格必须为正数，手数不能为负数")
                    direction = (row.get("买卖方向") or "").strip()
                    if direction not in directions:
                        unknown += 1
                    result.append({"time": "%02d:%02d:%02d" % (hour, minute, second), "seconds": hour * 3600 + minute * 60 + second, "price": price, "volume": volume, "side": directions.get(direction, "neutral"), "sequence": sequence})
                except (ValueError, TypeError) as exc:
                    bad += 1
                    if len(examples) < 3:
                        examples.append("第 " + str(reader.line_num) + " 行：" + str(exc))
        except csv.Error as exc:
            raise ValueError("CSV 结构损坏：" + str(exc)) from exc
        result.sort(key=lambda record: (record["seconds"], record["sequence"]))
        warnings = []
        if bad:
            warnings.append("跳过 " + str(bad) + " 条非法成交记录（" + "；".join(examples) + "）")
        if unknown:
            warnings.append(str(unknown) + " 条成交方向未知，按中性盘展示")
        return result, warnings
