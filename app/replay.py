"""Thread-safe, prefix-only replay driven by a monotonic trading clock."""

import bisect
import copy
import math
import re
import threading
import time
import uuid
from datetime import date as Date
from decimal import Decimal, InvalidOperation

from .indicators import finite_number, wilder_rsi


PRE_OPEN = 9 * 3600 + 25 * 60
OPEN = 9 * 3600 + 30 * 60
MORNING_END = 11 * 3600 + 30 * 60
AFTERNOON = 13 * 3600
CLOSE = 15 * 3600
LUNCH = AFTERNOON - MORNING_END
SPEEDS = (1, 5, 10, 30, 60)
ZERO = Decimal("0")


def parse_time(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}:\d{2}", value):
        raise ValueError("时间格式应为 HH:MM:SS")
    hours, minutes, seconds = map(int, value.split(":"))
    if hours > 23 or minutes > 59 or seconds > 59:
        raise ValueError("时间超出有效范围")
    return hours * 3600 + minutes * 60 + seconds


def time_label(seconds):
    seconds = int(seconds)
    return "%02d:%02d:%02d" % (seconds // 3600, seconds % 3600 // 60, seconds % 60)


def trading_x(seconds):
    """Minutes since 09:25, with the lunch break collapsed onto x=125."""
    if seconds >= AFTERNOON:
        seconds -= LUNCH
    elif seconds > MORNING_END:
        seconds = MORNING_END
    return (seconds - PRE_OPEN) / 60.0


def _decimal(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def _number(value):
    return finite_number(value)


def _phase(seconds):
    if seconds < OPEN:
        return "pre"
    if seconds <= MORNING_END or AFTERNOON <= seconds <= CLOSE:
        return "continuous"
    if seconds < AFTERNOON:
        return "lunch"
    return "post"


def _minute(seconds):
    if seconds in (MORNING_END, CLOSE):
        return seconds - 60
    return seconds // 60 * 60


class ReplaySession:
    def __init__(self, code, date, name, ticks, daily_rows, warnings=None, clock=None):
        Date.fromisoformat(date)
        self.id = uuid.uuid4().hex
        self.code, self.date, self.name = code, date, name
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self.last_access = self._clock()
        self._anchor = self.last_access
        self._warnings = list(warnings or [])
        self._ticks = []
        for sequence, source in enumerate(ticks):
            seconds = parse_time(source.get("time"))
            price, volume = _decimal(source.get("price")), _decimal(source.get("volume"))
            if price is None or price <= 0 or volume is None or volume < 0:
                raise ValueError("成交价格或成交量无效，无法创建回放")
            if _number(price) is None or _number(volume) is None:
                raise ValueError("成交价格或成交量超出支持范围")
            side = source.get("side", "neutral")
            self._ticks.append({"time": time_label(seconds), "seconds": seconds,
                                "price": price, "volume": volume,
                                "side": side if side in ("buy", "sell") else "neutral",
                                "sequence": source.get("sequence", sequence)})
        if not self._ticks:
            raise ValueError("该股票当天没有有效成交记录")
        self._ticks.sort(key=lambda item: (item["seconds"], item["sequence"]))
        self._seconds = [tick["seconds"] for tick in self._ticks]
        self._start = min(PRE_OPEN, self._seconds[0])
        self._end = self._seconds[-1]
        self._limit = max(CLOSE, self._end)
        self._compress_lunch = not any(MORNING_END < s < AFTERNOON for s in self._seconds)
        if not self._compress_lunch:
            self._warnings.append("源数据包含午休时段记录，已保留；本日播放不压缩午休时间。")
        if self._end > CLOSE:
            self._warnings.append("源数据包含15:00后的成交记录，已在盘后区域保留。")
        self._warnings.append("成交额与均价由成交价和手数估算；源记录未提供真实逐笔成交额。")
        self._historical = next((dict(row) for row in daily_rows if row["date"] == date), None)
        previous = [row for row in daily_rows
                    if row["date"] < date and (_decimal(row.get("close")) or ZERO) > 0]
        prior = max(previous, key=lambda row: row["date"]) if previous else None
        self._reference = _decimal(prior["close"]) if prior else None
        if self._reference is None:
            self._warnings.append("缺少上一有效交易日收盘价，涨跌额及百分比坐标暂不可用。")
        elif self._historical:
            close = _decimal(self._historical.get("close"))
            change = _decimal(self._historical.get("change"))
            if close is not None and change is not None:
                if abs(close - change - self._reference) > Decimal("0.005"):
                    self._reference = None
                    self._warnings.append("日K昨收与当日涨跌额口径不一致，基准价待确认，涨跌幅暂不可用。")
            else:
                self._warnings.append("当日日K缺少涨跌额，昨收口径未交叉校验。")
        if self._historical is None:
            self._warnings.append("缺少当日日K，回放结束后无法提供日K对照。")
        self._points = []
        self._summaries = [{"open": None, "high": None, "low": None, "close": None,
                            "volume": 0, "amount": 0, "average": None,
                            "change": None, "change_pct": None}]
        self._build_prefixes()
        self._status = "paused"
        self._speed = 10
        self._cursor = 0
        self._time = float(self._start)
        self._position = self._coordinate(self._time)
        self._version = 1

    def _coordinate(self, seconds):
        return trading_x(seconds) * 60.0 if self._compress_lunch else seconds - PRE_OPEN

    def _uncoordinate(self, value):
        if not self._compress_lunch:
            return value + PRE_OPEN
        result = value + PRE_OPEN
        return result + LUNCH if result > MORNING_END else result

    def _build_prefixes(self):
        volume = amount = ZERO
        opening = self._ticks[0]["price"]
        high = low = opening
        for tick in self._ticks:
            price = tick["price"]
            volume += tick["volume"]
            amount += price * tick["volume"] * 100
            average = amount / (volume * 100) if volume else None
            high, low = max(high, price), min(low, price)
            change = price - self._reference if self._reference is not None else None
            self._summaries.append({"open": _number(opening), "high": _number(high),
                                    "low": _number(low), "close": _number(price),
                                    "volume": _number(volume), "amount": _number(amount),
                                    "average": _number(average), "change": _number(change),
                                    "change_pct": _number(change / self._reference * 100)
                                    if change is not None else None})
            self._points.append({"time": tick["time"], "x": self._coordinate(tick["seconds"]) / 60.0,
                                 "price": _number(price), "average": _number(average),
                                 "phase": _phase(tick["seconds"])})

    def _advance(self, now):
        elapsed = max(0.0, now - self._anchor)
        self._anchor = now
        self.last_access = now
        if self._status != "playing" or elapsed == 0:
            return
        end_position = self._coordinate(self._end)
        self._position = min(end_position, self._position + elapsed * self._speed)
        self._time = (float(self._end) if self._position >= end_position
                      else self._uncoordinate(self._position))
        # At the collapsed lunch boundary, 11:30 and 13:00 are distinct instants.
        # Use original timestamps for inclusion, never coordinates to select rows.
        self._cursor = max(self._cursor, bisect.bisect_right(self._seconds, self._time))
        if self._cursor == len(self._ticks):
            self._status = "completed"
            self._time = float(self._end)
        self._version += 1

    def _validate(self, action, value):
        if action not in ("play", "pause", "reset", "step", "seek", "progress", "end", "speed"):
            raise ValueError("不支持的回放操作")
        if action == "speed":
            if isinstance(value, bool) or value not in SPEEDS:
                raise ValueError("回放倍速仅支持1、5、10、30、60")
        elif action == "step":
            if isinstance(value, bool) or value not in (-1, 1):
                raise ValueError("单步方向必须是1或-1")
        elif action == "seek":
            seconds = parse_time(value)
            if not self._start <= seconds <= self._limit:
                raise ValueError("定位时间应在%s至%s之间" % (time_label(self._start), time_label(self._limit)))
        elif action == "progress":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1 or not math.isfinite(value):
                raise ValueError("回放进度必须在0到1之间")

    def control(self, action, value=None):
        with self._lock:
            # Invalid commands must not advance a playing session or mutate it.
            self._validate(action, value)
            now = self._clock()
            self._advance(now)
            if action == "play":
                if self._status == "completed":
                    self._cursor, self._time = 0, float(self._start)
                    self._position = self._coordinate(self._time)
                self._status = "playing"
            elif action == "pause":
                if self._status != "completed":
                    self._status = "paused"
            elif action == "speed":
                self._speed = int(value)
            elif action == "reset":
                self._cursor, self._time = 0, float(self._start)
                self._position = self._coordinate(self._time)
                self._status = "paused"
            elif action == "step":
                self._cursor = max(0, min(len(self._ticks), self._cursor + int(value)))
                self._time = float(self._seconds[self._cursor - 1] if self._cursor else self._start)
                self._position = self._coordinate(self._time)
                self._status = "completed" if self._cursor == len(self._ticks) else "paused"
            elif action in ("seek", "progress", "end"):
                if action == "seek":
                    self._time = float(parse_time(value))
                elif action == "end" or value == 1:
                    self._time = float(self._end)
                elif value == 0:
                    self._time = float(self._start)
                else:
                    start = self._coordinate(self._start)
                    target = start + (self._coordinate(self._end) - start) * value
                    self._time = self._uncoordinate(target)
                self._position = self._coordinate(self._time)
                self._cursor = bisect.bisect_right(self._seconds, self._time)
                if action == "progress" and value == 0:
                    self._cursor = 0
                self._status = "completed" if self._cursor == len(self._ticks) else "paused"
            self._anchor = now
            self.last_access = now
            self._version += 1
            return self._snapshot()

    def frame(self):
        with self._lock:
            self._advance(self._clock())
            return self._snapshot()

    def _minutes(self):
        buckets = {}
        for tick in self._ticks[:self._cursor]:
            key = _minute(tick["seconds"])
            bucket = buckets.setdefault(key, {"volume": ZERO, "buy": ZERO, "sell": ZERO,
                                               "neutral": ZERO, "close": None,
                                               "phase": _phase(tick["seconds"])})
            bucket["volume"] += tick["volume"]
            bucket[tick["side"]] += tick["volume"]
            bucket["close"] = tick["price"]
        # Missing continuous-session minutes advance with clock time, even if no
        # fresh transaction has arrived. Lunch and pre/post sessions are not filled.
        for start, end in ((OPEN, MORNING_END), (AFTERNOON, CLOSE)):
            if self._time < start:
                continue
            upper = min(int(self._time) // 60 * 60, end - 60)
            for key in range(start, upper + 1, 60):
                buckets.setdefault(key, {"volume": ZERO, "buy": ZERO, "sell": ZERO,
                                         "neutral": ZERO, "close": None, "phase": "continuous"})
        result, continuous, closes = [], [], []
        previous = None
        for key in sorted(buckets):
            bucket = buckets[key]
            if bucket["close"] is not None:
                previous = bucket["close"]
            row = {"time": time_label(key)[:5], "x": self._coordinate(key) / 60.0,
                   "volume": _number(bucket["volume"]), "buy": _number(bucket["buy"]),
                   "sell": _number(bucket["sell"]), "neutral": _number(bucket["neutral"]),
                   "close": _number(previous), "phase": bucket["phase"],
                   "rsi6": None, "rsi12": None, "rsi24": None}
            result.append(row)
            if bucket["phase"] == "continuous":
                continuous.append(row)
                closes.append(row["close"])
        for period in (6, 12, 24):
            for row, value in zip(continuous, wilder_rsi(closes, period)):
                row["rsi%d" % period] = value
        return result

    def _comparison(self):
        if self._status != "completed" or self._historical is None:
            return None
        fields = ("open", "high", "low", "close", "volume", "amount")
        historical = {key: _number(self._historical.get(key)) for key in fields}
        replayed = {key: self._summaries[self._cursor][key] for key in fields}
        differences = []
        for field in fields:
            left, right = _decimal(historical[field]), _decimal(replayed[field])
            if left is not None and right is not None and abs(right - left) > Decimal("0.0000001"):
                differences.append({"field": field, "historical": historical[field],
                                    "replayed": replayed[field], "difference": _number(right - left)})
        return {"historical": historical, "replayed": replayed, "differences": differences}

    def _snapshot(self):
        duration = self._coordinate(self._end) - self._coordinate(self._start)
        progress = (self._position - self._coordinate(self._start)) / duration if duration > 0 else 0
        if self._status == "completed":
            progress = 1.0
        closing_x = self._coordinate(CLOSE) / 60.0
        axis_min = min(0.0, self._coordinate(self._start) / 60.0)
        axis_max = max(closing_x, self._coordinate(self._end) / 60.0)
        axis_ticks = [[0, "09:25"], [5, "09:30"]]
        if self._compress_lunch:
            axis_ticks.append([125, "11:30 / 13:00"])
        else:
            axis_ticks.extend([[125, "11:30"], [215, "13:00"]])
        axis_ticks.append([closing_x, "15:00"])
        if axis_min < 0:
            axis_ticks.insert(0, [axis_min, time_label(self._start)[:5]])
        if axis_max > closing_x:
            axis_ticks.append([axis_max, time_label(self._end)[:5]])
        trades = [{"time": tick["time"], "price": _number(tick["price"]),
                   "volume": _number(tick["volume"]), "side": tick["side"],
                   "phase": _phase(tick["seconds"])}
                  for tick in reversed(self._ticks[max(0, self._cursor - 80):self._cursor])]
        return {"id": self.id, "code": self.code, "name": self.name, "date": self.date,
                "version": self._version, "status": self._status, "speed": self._speed,
                "cursor": self._cursor, "total": len(self._ticks), "time": time_label(self._time),
                "progress": max(0.0, min(1.0, progress)), "reference": _number(self._reference),
                "warnings": list(self._warnings), "summary": dict(self._summaries[self._cursor]),
                "points": copy.deepcopy(self._points[:self._cursor]), "minutes": self._minutes(),
                "trades": trades, "axis": {"min": axis_min, "max": axis_max, "ticks": axis_ticks},
                "comparison": self._comparison()}
