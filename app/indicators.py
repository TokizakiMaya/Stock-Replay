"""Deterministic indicators with explicit warm-up and no future samples."""

import math
from collections import deque
from typing import Iterable, List, Optional


def finite_number(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def sma(values: Iterable, period: int) -> List[Optional[float]]:
    """Simple mean of the last ``period`` valid observations, aligned to input."""
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("均线周期必须是正整数")
    window = deque()
    total = 0.0
    result = []
    for value in values:
        number = finite_number(value)
        if number is None:
            result.append(None)
            continue
        window.append(number)
        total += number
        if len(window) > period:
            total -= window.popleft()
        result.append(finite_number(total / period) if len(window) == period else None)
    return result


def ema(values: Iterable, period: int) -> List[Optional[float]]:
    """EMA seeded by the first period valid samples, not by the first price."""
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("EMA周期必须是正整数")
    seed = []
    previous = None
    alpha = 2.0 / (period + 1.0)
    result = []
    for value in values:
        number = finite_number(value)
        if number is None:
            result.append(None)
            continue
        if previous is None:
            seed.append(number)
            if len(seed) == period:
                previous = sum(seed) / period
        else:
            previous = alpha * number + (1.0 - alpha) * previous
        result.append(finite_number(previous))
    return result


def wilder_rsi(values: Iterable, period: int) -> List[Optional[float]]:
    """Wilder RSI; period price differences are required for the first output."""
    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("RSI周期必须是正整数")
    previous = None
    gains = losses = 0.0
    count = 0
    result = []
    for value in values:
        number = finite_number(value)
        if number is None:
            result.append(None)
            continue
        if previous is None:
            previous = number
            result.append(None)
            continue
        change = number - previous
        previous = number
        gain, loss = max(change, 0.0), max(-change, 0.0)
        if count < period:
            gains += gain
            losses += loss
            count += 1
            if count < period:
                result.append(None)
                continue
            gains /= period
            losses /= period
        else:
            gains = (gains * (period - 1) + gain) / period
            losses = (losses * (period - 1) + loss) / period
        if gains == 0.0 and losses == 0.0:
            result.append(50.0)
        elif losses == 0.0:
            result.append(100.0)
        elif gains == 0.0:
            result.append(0.0)
        else:
            result.append(finite_number(100.0 - 100.0 / (1.0 + gains / losses)))
    return result


def daily_indicators(rows, trix_period=12, signal_period=20):
    closes = [row.get("close") for row in rows]
    volumes = [row.get("volume") for row in rows]
    result = {"ma%d" % n: sma(closes, n) for n in (5, 10, 20, 30)}
    result.update({"vma%d" % n: sma(volumes, n) for n in (5, 10, 20)})
    triple = ema(ema(ema(closes, trix_period), trix_period), trix_period)
    trix = []
    previous = None
    for current in triple:
        value = None
        if current is not None:
            if previous is not None and previous != 0:
                value = finite_number((current / previous - 1.0) * 100.0)
            previous = current
        trix.append(value)
    result["trix"] = trix
    result["trma"] = sma(trix, signal_period)
    return result


def macd(values: Iterable, fast: int = 12, slow: int = 26, signal: int = 9):
    """MACD with the same SMA-seeded EMA warm-up as the chart indicators.

    DIF first exists at sample 26, DEA at sample 34 for the defaults. A
    confirmed crossing consequently needs at least 35 samples; an unseeded
    previous DEA must never be treated as zero.
    """
    for value in (fast, slow, signal):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("MACD 周期必须是正整数")
    if fast >= slow:
        raise ValueError("MACD 快线周期必须小于慢线周期")
    prices = list(values)
    fast_values, slow_values = ema(prices, fast), ema(prices, slow)
    dif = [finite_number(left - right) if left is not None and right is not None else None
           for left, right in zip(fast_values, slow_values)]
    dea = ema(dif, signal)
    hist = [finite_number(2 * (left - right)) if left is not None and right is not None else None
            for left, right in zip(dif, dea)]
    return {"dif": dif, "dea": dea, "hist": hist}
