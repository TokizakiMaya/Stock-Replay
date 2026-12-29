"""Persistent, single-stock 15-minute paper accounts with prefix-only charts.

This is a deliberately simplified close-price simulator: integer 100-share lots,
optional next-observed-date availability, no fees or market matching. Original
market files are never written. An account keeps its own immutable price snapshot.
"""
import bisect
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .indicators import daily_indicators


SLOTS = ("09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
         "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00")
STAGES = ("09:25", "09:30") + SLOTS
ZERO = Decimal("0")
CENT = Decimal("0.01")


class PaperConflict(ValueError):
    """An action cannot safely be applied to the requested account version."""


def _decimal(value, label):
    if isinstance(value, bool) or value is None:
        raise ValueError(label + "必须是有效数字")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(label + "必须是有效数字")
    if not result.is_finite():
        raise ValueError(label + "必须是有限数字")
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _cash(value):
    result = _decimal(value, "初始资金")
    if not Decimal("1000") <= result <= Decimal("1000000000") or result % CENT:
        raise ValueError("初始资金须在 1,000 至 1,000,000,000 元之间，最多两位小数")
    return result.quantize(CENT)


def _id(value, label="练习编号"):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", value):
        raise ValueError(label + "格式不正确")
    return value


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("起始时间须为 YYYY-MM-DD HH:MM:SS")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ValueError("起始时间须为 YYYY-MM-DD HH:MM:SS")
    if parsed.strftime("%Y-%m-%d %H:%M:%S") != value or value[11:16] not in STAGES or value[16:] != ":00":
        raise ValueError("起始时间必须是实际存在的竞价或 15 分钟 K 线时刻")
    return value


def _date(value):
    if not isinstance(value, str):
        raise ValueError("起始日期须为 YYYY-MM-DD")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise ValueError("起始日期须为 YYYY-MM-DD")
    if parsed.strftime("%Y-%m-%d") != value:
        raise ValueError("起始日期须为 YYYY-MM-DD")
    return value


class PaperStore:
    def __init__(self, repository, db_path):
        self.repository = repository
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS paper_snapshots (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, signature TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL,
                    state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_requests (
                    account_id TEXT NOT NULL, request_id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(account_id, request_id));
                CREATE TABLE IF NOT EXISTS paper_creations (
                    request_id TEXT PRIMARY KEY, payload TEXT NOT NULL, account_id TEXT NOT NULL);
            """)

    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            yield connection
        finally:
            connection.close()

    def _signature(self, code):
        settings = getattr(self.repository, "settings", None)
        if settings is None:
            return []  # Synthetic repositories still use immutable SQLite snapshots.
        result = []
        for kind, original, directories in (
            ("daily", settings.history_dirs, getattr(settings, "all_history_dirs", settings.history_dirs)),
            ("minute", settings.history_15m_dirs, getattr(settings, "all_history_15m_dirs", settings.history_15m_dirs)),
        ):
            for directory in directories:
                path = Path(directory) / (code + "_kline.json")
                try:
                    stat = path.stat()
                    result.append([kind, str(path.resolve()), stat.st_size, stat.st_mtime_ns])
                except FileNotFoundError:
                    # Adding the updater must not invalidate old accounts until
                    # a stock actually has an overlay file. Original paths keep
                    # their historical missing-file signature convention.
                    if directory in original:
                        result.append([kind, str(path.resolve()), None, None])
        return result

    def _snapshot(self, code):
        before = self._signature(code)
        minute = self.repository.intraday(code)
        try:
            daily = self.repository.daily(code)
        except (FileNotFoundError, ValueError):
            daily = {"rows": []}
        after = self._signature(code)
        if before != after:
            raise PaperConflict("读取期间行情文件发生变化，请重新创建练习")
        stages = []
        for original in minute["rows"]:
            stamp = original.get("time", "")
            if not isinstance(stamp, str) or len(stamp) != 19 or stamp[16:] != ":00":
                continue
            if stamp[11:16] not in STAGES:
                continue
            row = {key: original.get(key) for key in ("open", "high", "low", "close", "volume", "amount", "source")}
            row.update(time=stamp, date=stamp[:10], turnover_pct=None)
            for key in ("open", "high", "low", "close", "volume"):
                value = _decimal(row[key], "行情" + key)
                if value < 0 or (key != "volume" and value == 0):
                    raise ValueError("存在无效行情价格或成交量")
                row[key] = float(value)
            if row["high"] < max(row["open"], row["low"], row["close"]) or row["low"] > min(row["open"], row["close"]):
                raise ValueError("存在无效开高低收关系")
            if row["amount"] is not None:
                row["amount"] = float(_decimal(row["amount"], "成交额"))
            stages.append(row)
        stages.sort(key=lambda row: row["time"])
        if not stages:
            raise ValueError("该股票没有可用于模拟的竞价或 15 分钟 K 线")
        if len({row["time"] for row in stages}) != len(stages):
            raise ValueError("分钟时间重复，不能建立练习")
        previous = None
        for row in stages:
            close = _decimal(row["close"], "价格")
            row["change"] = float(close - previous) if previous is not None else None
            row["change_pct"] = float((close / previous - 1) * 100) if previous else None
            previous = close
        snapshot = {"format_version": 2, "code": code, "name": str(minute.get("name") or code), "minute": stages,
                    "daily": sorted(daily.get("rows", []), key=lambda row: row["date"]),
                    "price_basis": minute.get("price_basis") or "源数据价格 · 复权口径未确认"}
        return snapshot, after

    @staticmethod
    def _load(connection, account_id):
        row = connection.execute("""SELECT a.state,a.created_at,a.updated_at,s.data,s.signature
            FROM paper_accounts a JOIN paper_snapshots s ON a.snapshot_id=s.id WHERE a.id=?""", (account_id,)).fetchone()
        if row is None:
            raise FileNotFoundError("未找到该模拟练习，请新建或选择已有练习")
        state, snapshot = json.loads(row["state"]), json.loads(row["data"])
        if snapshot.get("format_version", 1) < 2:
            # Old ledgers stored auctions separately and cursors counted only
            # regular bars. Resolve the timestamp before merging so no existing
            # account, cash, holding, or trade can move to a different moment.
            current_time = state.get("time") or snapshot["minute"][state["cursor"]]["time"]
            merged = {bar["time"]: bar for bar in snapshot.get("auctions", [])}
            merged.update({bar["time"]: bar for bar in snapshot["minute"]})
            snapshot["minute"] = sorted(merged.values(), key=lambda bar: bar["time"])
            times = [bar["time"] for bar in snapshot["minute"]]
            state["cursor"] = bisect.bisect_left(times, current_time)
            if state["cursor"] == len(times) or times[state["cursor"]] != current_time:
                raise ValueError("旧练习时点不在保存的行情快照中")
            snapshot["format_version"] = 2
            snapshot.pop("auctions", None)
        return state, snapshot, json.loads(row["signature"])

    def create(self, code, start_time=None, initial_cash=100000, t_plus_one=True, request_id=None, start_date=None,
               signal=None):
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("股票代码必须是六位数字")
        money = _cash(initial_cash)
        if not isinstance(t_plus_one, bool):
            raise ValueError("T+1 设置必须是布尔值")
        if start_time is not None:
            _timestamp(start_time)
        if start_date is not None:
            _date(start_date)
            if start_time is not None:
                raise ValueError("起始日期和精确起始时间不能同时指定")
        if request_id is not None:
            _id(request_id, "请求编号")
        creation = {"code": code, "start_time": start_time, "initial_cash": str(money), "t_plus_one": t_plus_one}
        if start_date is not None:
            creation["start_date"] = start_date
        if signal is not None:
            if (not isinstance(signal, dict) or signal.get("code") != code or signal.get("period") != "d"
                    or signal.get("signal_time") != start_time or start_time is None
                    or start_time[11:] != "15:00:00" or signal.get("date") != start_time[:10]):
                raise ValueError("信号练习必须从日 K 金叉当天 15:00 开始")
            creation["signal"] = signal
        payload = _json(creation)
        if request_id is not None:
            with self._connection() as connection:
                old = connection.execute("SELECT payload,account_id FROM paper_creations WHERE request_id=?", (request_id,)).fetchone()
                if old:
                    if old["payload"] != payload:
                        raise PaperConflict("同一请求编号不能用于不同的新建参数")
                    return self.get(old["account_id"])
        snapshot, signature = self._snapshot(code)
        if signal is not None:
            # Validate solely on this account's daily prefix, never on its
            # intraday prices or the performance after the historical event.
            from .screener import daily_signal_points
            events = daily_signal_points(snapshot["daily"], code, snapshot["name"], signal["date"], signal["date"])
            verified = next((event for event in events if event["signal_id"] == signal.get("signal_id")), None)
            if verified is None or any(verified[key] != signal.get(key) for key in
                                       ("date", "signal_time", "close", "dif", "dea", "hist")):
                raise PaperConflict("该日 K 信号与本次读取的历史数据不一致，请重新筛选；原练习已保留")
        times = [row["time"] for row in snapshot["minute"]]
        if start_date is not None:
            index = bisect.bisect_left(times, start_date)
            if index == len(times) or times[index][:10] != start_date:
                raise ValueError("所选日期没有该股票的 15 分钟数据，请更换起点")
        elif start_time is None:
            dates = sorted({row["date"] for row in snapshot["minute"]})
            start_day = dates[max(0, len(dates) - 20)]
            index = bisect.bisect_left(times, start_day)
        else:
            index = bisect.bisect_left(times, start_time)
            if index == len(times) or times[index] != start_time:
                raise ValueError("所选时刻没有该股票的竞价或 15 分钟 K 线，请更换起点")
        account_id = uuid.uuid4().hex
        state = {"id": account_id, "code": code, "name": snapshot["name"], "cursor": index,
                 "start_time": times[index], "version": 0, "initial_cash": str(money),
                 "cash": str(money), "realized_pnl": "0", "t_plus_one": t_plus_one,
                 "lots": [], "trades": [], "navigation_warning": None}
        if signal is not None:
            state["signal"] = dict(signal)
        encoded = _json(snapshot)
        snapshot_id = hashlib.sha256((encoded + _json(signature)).encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if request_id is not None:
                    old = connection.execute("SELECT payload,account_id FROM paper_creations WHERE request_id=?", (request_id,)).fetchone()
                    if old:
                        if old["payload"] != payload:
                            raise PaperConflict("同一请求编号不能用于不同的新建参数")
                        state, snapshot, signature = self._load(connection, old["account_id"])
                        connection.commit()
                        return self._frame(state, snapshot, signature)
                connection.execute("INSERT OR IGNORE INTO paper_snapshots VALUES (?,?,?)", (snapshot_id, encoded, _json(signature)))
                connection.execute("INSERT INTO paper_accounts VALUES (?,?,?,?,?)", (account_id, snapshot_id, _json(state), now, now))
                if request_id is not None:
                    connection.execute("INSERT INTO paper_creations VALUES (?,?,?)", (request_id, payload, account_id))
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return self._frame(state, snapshot, signature)

    def get(self, account_id):
        _id(account_id)
        with self._connection() as connection:
            state, snapshot, signature = self._load(connection, account_id)
        return self._frame(state, snapshot, signature)

    def list_sessions(self, limit=20):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("练习列表数量须为 1 至 100")
        with self._connection() as connection:
            rows = connection.execute("SELECT state,created_at,updated_at FROM paper_accounts ORDER BY updated_at DESC,id DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            state = json.loads(row["state"])
            result.append({key: state[key] for key in ("id", "code", "name", "version", "start_time")})
            result[-1].update(time=state.get("time", state["start_time"]), initial_cash=float(state["initial_cash"]),
                              cash=float(state["cash"]), trade_count=len(state["trades"]),
                              created_at=row["created_at"], updated_at=row["updated_at"])
        return result

    def control(self, account_id, action, expected_version, request_id, steps=1):
        if action not in ("step", "next_day"):
            raise ValueError("模拟练习只支持向前推进或下一有数据交易日；重新开始请新建练习")
        if isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= 16:
            raise ValueError("推进根数必须是 1 至 16 的整数")
        return self._mutate(account_id, {"kind": "control", "action": action, "steps": steps,
                                        "expected_version": expected_version}, request_id)

    def order(self, account_id, side, quantity, expected_version, request_id):
        if side not in ("buy", "sell"):
            raise ValueError("操作必须是买入或卖出")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0 or quantity % 100 or quantity > 100000000:
            raise ValueError("买卖数量必须为正的 100 股整数倍，最多 100,000,000 股")
        return self._mutate(account_id, {"kind": "order", "side": side, "quantity": quantity,
                                        "expected_version": expected_version}, request_id)

    def _mutate(self, account_id, payload, request_id):
        _id(account_id)
        _id(request_id, "请求编号")
        version = payload["expected_version"]
        if isinstance(version, bool) or not isinstance(version, int) or not 0 <= version <= 1000000000:
            raise ValueError("版本号必须是非负整数")
        encoded = _json(payload)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                state, snapshot, signature = self._load(connection, account_id)
                previous = connection.execute("SELECT payload FROM paper_requests WHERE account_id=? AND request_id=?", (account_id, request_id)).fetchone()
                if previous is not None:
                    if previous["payload"] != encoded:
                        raise PaperConflict("同一请求编号不能用于不同操作")
                    connection.commit()
                    return self._frame(state, snapshot, signature)
                if self._signature(state["code"]) != signature:
                    raise PaperConflict("行情源文件已变化，旧练习已冻结；可查看原快照，请新建练习继续")
                if version != state["version"]:
                    raise PaperConflict("账户已更新，请刷新到最新状态后重新操作")
                if payload["kind"] == "order":
                    self._fill(state, snapshot, payload["side"], payload["quantity"])
                else:
                    self._advance(state, snapshot, payload["action"], payload["steps"])
                state["version"] += 1
                state["time"] = snapshot["minute"][state["cursor"]]["time"]
                connection.execute("UPDATE paper_accounts SET state=?,updated_at=? WHERE id=?", (_json(state), datetime.now(timezone.utc).isoformat(), account_id))
                connection.execute("INSERT INTO paper_requests VALUES (?,?,?)", (account_id, request_id, encoded))
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return self._frame(state, snapshot, signature)

    @staticmethod
    def _advance(state, snapshot, action, steps):
        bars, start = snapshot["minute"], state["cursor"]
        if start == len(bars) - 1:
            raise ValueError("已到可用分钟数据末尾")
        target = min(len(bars) - 1, start + steps)
        if action == "next_day":
            target = start + 1
            while target < len(bars) and bars[target]["date"] == bars[start]["date"]:
                target += 1
            if target == len(bars):
                raise ValueError("之后没有另一个有分钟数据的交易日")
        warnings = []
        for index in range(start + 1, target + 1):
            previous, current = bars[index - 1], bars[index]
            if previous["date"] != current["date"]:
                warnings.append("已进入下一有分钟记录日期；无独立交易日历，日期间隔可能包含休市或缺失，未补造行情")
            elif (current["time"][11:16] in SLOTS and previous["time"][11:16] in SLOTS
                  and SLOTS.index(current["time"][11:16]) - SLOTS.index(previous["time"][11:16]) != 1):
                warnings.append("可见分钟记录中存在缺失槽位，本次跳至下一已有 K 线，未补造成交")
            if previous.get("source") != current.get("source"):
                warnings.append("当前可见数据来源发生切换，盈亏仍按原价简化计算")
        state["cursor"] = target
        state["navigation_warning"] = "；".join(dict.fromkeys(warnings)) or None

    @staticmethod
    def _available(state, day):
        return sum(lot["quantity"] for lot in state["lots"] if not state["t_plus_one"] or lot["date"] < day)

    def _fill(self, state, snapshot, side, quantity):
        bar = snapshot["minute"][state["cursor"]]
        if _decimal(bar["volume"], "成交量") <= 0:
            raise ValueError("当前 K 线成交量为零，不能模拟成交")
        price = _decimal(bar["close"], "价格")
        amount = price * quantity
        cash = Decimal(state["cash"])
        pnl = ZERO
        if side == "buy":
            if amount > cash:
                raise ValueError("可用资金不足")
            cash -= amount
            state["lots"].append({"date": bar["date"], "quantity": quantity, "price": str(price)})
        else:
            if quantity > self._available(state, bar["date"]):
                raise ValueError("可卖数量不足；启用 T+1 时，当日买入的股份须进入之后有数据的日期才能卖出")
            remaining, cost = quantity, ZERO
            # FIFO preserves each acquisition day's availability and exact cost.
            for lot in state["lots"]:
                if remaining == 0:
                    break
                if state["t_plus_one"] and lot["date"] >= bar["date"]:
                    continue
                taken = min(remaining, lot["quantity"])
                remaining -= taken
                lot["quantity"] -= taken
                cost += Decimal(lot["price"]) * taken
            state["lots"] = [lot for lot in state["lots"] if lot["quantity"]]
            pnl = amount - cost
            cash += amount
        state["cash"] = str(cash)
        state["realized_pnl"] = str(Decimal(state["realized_pnl"]) + pnl)
        state["trades"].append({"id": uuid.uuid4().hex, "side": side, "quantity": quantity,
                                "price": float(price), "amount": float(amount), "time": bar["time"],
                                "realized_pnl": float(pnl), "cash_after": float(cash)})

    @staticmethod
    def _chart(rows, limit, start=0):
        indicators = daily_indicators(rows)
        selected = rows[start:]
        return {"rows": selected[-limit:],
                "indicators": {key: values[start:][-limit:] for key, values in indicators.items()},
                "visible_count": len(selected), "display_count": min(len(selected), limit)}

    def _frame(self, state, snapshot, signature):
        cursor = state["cursor"]
        current = snapshot["minute"][cursor]
        time, day = current["time"], current["date"]
        visible = snapshot["minute"][:cursor + 1]
        daily = [{**row, "partial": False} for row in snapshot["daily"] if row["date"] < day]
        today = [row for row in visible if row["date"] == day]
        all_today = [row for row in snapshot["minute"] if row["date"] == day]
        expected = [slot for slot in SLOTS if slot <= time[11:16]]
        missing_seen = set(expected) - {row["time"][11:16] for row in today}
        close = Decimal(str(current["close"]))
        reference = Decimal(str(daily[-1]["close"])) if daily else None
        amounts = [row.get("amount") for row in today]
        observed_regular = {row["time"][11:16] for row in today if row["time"][11:16] in SLOTS}
        complete = time[11:16] == "15:00" and observed_regular == set(SLOTS)
        # The current day's independent daily row contains prices that may not
        # have happened yet. Form its candle only from the visible stages,
        # retaining any auction's original OHLC and volume exactly once.
        daily.append({"date": day, "time": day, "open": today[0]["open"],
                      "high": max(row["high"] for row in today), "low": min(row["low"] for row in today),
                      "close": float(close),
                      "volume": float(sum((Decimal(str(row["volume"])) for row in today), ZERO)),
                      "amount": float(sum((Decimal(str(value)) for value in amounts), ZERO))
                                if all(value is not None for value in amounts) else None,
                      "change": float(close - reference) if reference is not None else None,
                      "change_pct": float((close / reference - 1) * 100) if reference else None,
                      "turnover_pct": None, "partial": not complete, "complete": complete,
                      "observed_bars": len(observed_regular), "expected_bars": len(SLOTS),
                      "source": "visible_minutes", "as_of": time})
        signal = state.get("signal")
        signal_daily = None
        if signal and signal["date"] == day and time[11:] == "15:00:00":
            signal_daily = next((row for row in snapshot["daily"] if row["date"] == day), None)
            if signal_daily is not None:
                # At the daily signal close, all of this daily row is known.
                # Show the exact daily source used to determine the event,
                # even if the separate intraday source has small differences.
                daily[-1] = {**signal_daily, "partial": False, "complete": True,
                             "source": "daily_signal_close", "as_of": time,
                             "observed_bars": len(observed_regular), "expected_bars": len(SLOTS)}
        changed = self._signature(state["code"]) != signature
        quantity = sum(lot["quantity"] for lot in state["lots"])
        cost = sum((Decimal(lot["price"]) * lot["quantity"] for lot in state["lots"]), ZERO)
        cash, initial = Decimal(state["cash"]), Decimal(state["initial_cash"])
        market_value = close * quantity
        equity = cash + market_value
        warnings = ["按当前已展示阶段的收盘价模拟成交；不模拟撮合、涨跌停、滑点、费用或成交容量",
                    "原价模拟，除权分红与公司行动未处理；当天日 K 按已展示的分钟阶段实时合成，不使用当天未来价格",
                    "分钟图仅显示当天已走过的实际 K 线，09:25、09:30 竞价保留源时间，缺失不补造"]
        if state["t_plus_one"]:
            warnings.append("简化 T+1：买入日不可卖，在下一有分钟记录日期解锁；不补充无数据日期")
        if not any(row["date"] < day for row in snapshot["daily"]):
            warnings.append("没有可用的此前日 K，日 K 图仅显示当前可见分钟合成结果")
        if missing_seen:
            warnings.append("当天截至当前时刻缺少部分常规分钟槽位，合成日 K 不完整，缺失未补零")
        if any(row.get("amount") is None for row in today):
            warnings.append("当天可见记录缺少成交额，缺失金额保持为空")
        if state.get("navigation_warning"):
            warnings.append(state["navigation_warning"])
        if changed:
            warnings.append("行情源文件已变化，旧练习按已保存快照冻结展示；请新建练习继续交易或推进")
        if signal:
            warnings.append("MACD 信号仅使用日 K；信号日收盘展示当时已知的日 K 源数据，15 分钟仅用于阶段回放")
        if signal_daily is not None and signal_daily["close"] != float(close):
            warnings.append("信号日 K 收盘价与 15 分钟末阶段价格存在源差异；信号价取日 K，模拟成交价取当前分钟阶段")
        result = {"id": state["id"], "code": state["code"], "name": state["name"],
                  "signal": signal,
                  "version": state["version"], "time": time, "date": day, "start_time": state["start_time"],
                  "current_price": float(close), "price_basis": snapshot["price_basis"],
                  "initial_cash": float(initial), "cash": float(cash), "equity": float(equity),
                  "realized_pnl": float(Decimal(state["realized_pnl"])), "total_pnl": float(equity - initial),
                  "total_return_pct": float((equity / initial - 1) * 100),
                  "position": {"quantity": quantity, "available": self._available(state, day),
                               "average_cost": float(cost / quantity) if quantity else None,
                               "market_value": float(market_value), "unrealized_pnl": float(market_value - cost)},
                  "minute": self._chart(visible, 320, start=len(visible) - len(today)),
                  "daily": self._chart(daily, 260),
                  "day_progress": {"date": day, "shown": len(today), "total": len(all_today),
                                   "first_time": all_today[0]["time"], "last_time": all_today[-1]["time"],
                                   "completed": len(today) == len(all_today)},
                  "trades": state["trades"], "warnings": warnings,
                  "source_changed": changed, "available_end": cursor == len(snapshot["minute"]) - 1,
                  "can_advance": not changed and cursor < len(snapshot["minute"]) - 1,
                  "can_next_day": not changed and snapshot["minute"][-1]["date"] > day,
                  "can_trade": not changed and current["volume"] > 0,
                  "rules": {"lot_size": 100, "t_plus_one": state["t_plus_one"], "fees": 0,
                            "fill_model": "current_bar_close", "cost_method": "FIFO", "single_stock": True}}
        return result
