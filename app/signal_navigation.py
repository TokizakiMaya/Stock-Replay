"""Navigate historical daily MACD events, starting exactly at the signal close."""
import hashlib
import json
import re

from .paper import PaperConflict, _id, _json


class SignalNavigator:
    def __init__(self, store, repository, screens):
        self.store, self.repository, self.screens = store, repository, screens
        with store._connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS paper_signal_requests (
                account_id TEXT NOT NULL, request_id TEXT NOT NULL,
                payload TEXT NOT NULL, plan TEXT NOT NULL,
                PRIMARY KEY(account_id, request_id))""")

    @staticmethod
    def _existing(connection, account_id, request_id, payload):
        row = connection.execute("SELECT payload,plan FROM paper_signal_requests WHERE account_id=? AND request_id=?",
                                 (account_id, request_id)).fetchone()
        if row is None:
            return None
        if row["payload"] != payload:
            raise PaperConflict("同一请求编号不能用于不同的信号点操作")
        return json.loads(row["plan"])

    def _target(self, job_id, signal_id, direction, current_signal_id):
        job = self.screens.get(job_id)
        if job["status"] != "completed":
            raise ValueError("请等待日 K 信号点扫描完成，不能使用部分结果")
        if job["period"] != "d":
            raise ValueError("只支持日 K MACD 信号点，15 分钟仅用于回放")
        events = sorted(job["results"], key=lambda item: (item["signal_time"], item["code"]))
        ids = [item["signal_id"] for item in events]
        if signal_id is not None:
            if signal_id not in ids:
                raise ValueError("所选信号点不在本次扫描结果中")
            candidates = [events[ids.index(signal_id)]]
        elif current_signal_id is not None:
            if current_signal_id not in ids:
                raise ValueError("当前信号点不在本次扫描结果中，请从列表选择信号")
            index = ids.index(current_signal_id)
            candidates = events[index + 1:] if direction == "next" else list(reversed(events[:index]))
        else:
            candidates = events if direction == "next" else list(reversed(events))
        skipped = 0
        for event in candidates:
            # Never substitute a later stage or another date for a missing
            # close: the visible chart must end at the actual signal moment.
            try:
                rows = self.repository.intraday(event["code"])["rows"]
                present = any(row.get("time") == event["signal_time"] for row in rows)
            except (FileNotFoundError, ValueError, OSError):
                present = False
            if present:
                return {**event, "job_id": job_id}, skipped
            if signal_id is not None:
                raise ValueError("该信号日缺少 15:00 回放阶段，无法精确停在信号点；原练习已保留")
            skipped += 1
        raise ValueError("这个方向没有更多可回放的信号点（已跳过 %d 个缺收盘阶段的信号）；原练习已保留" % skipped)

    def open(self, account_id, expected_version, request_id, job_id,
             signal_id=None, direction=None, current_signal_id=None):
        for value, label in ((account_id, "练习编号"), (request_id, "请求编号"), (job_id, "筛选任务编号")):
            _id(value, label)
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("账户版本必须是非负整数")
        if (signal_id is None) == (direction is None) or direction not in (None, "next", "previous"):
            raise ValueError("请选择信号点或前后导航方向")
        if signal_id is not None and current_signal_id is not None:
            raise ValueError("直接选择信号点时不接受导航游标")
        for value in (signal_id, current_signal_id):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9]{6}_d_[0-9]{8}", value)):
                raise ValueError("信号点编号格式不正确")
        payload = _json({"expected_version": expected_version, "job_id": job_id, "signal_id": signal_id,
                         "direction": direction, "current_signal_id": current_signal_id})
        with self.store._connection() as connection:
            plan = self._existing(connection, account_id, request_id, payload)
        if plan is None:
            frame = self.store.get(account_id)
            if frame["version"] != expected_version:
                raise PaperConflict("账户已更新，请同步后再选择信号点")
            if frame["source_changed"]:
                raise PaperConflict("源数据已变化，请开始新练习后再选择信号点")
            signal, skipped = self._target(job_id, signal_id, direction, current_signal_id)
            proposed = {"signal": signal, "initial_cash": frame["initial_cash"],
                        "t_plus_one": frame["rules"]["t_plus_one"],
                        "navigation": {"from_code": frame["code"], "skipped": skipped}}
            with self.store._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    plan = self._existing(connection, account_id, request_id, payload)
                    if plan is None:
                        state, _, signature = self.store._load(connection, account_id)
                        if state["version"] != expected_version:
                            raise PaperConflict("账户已更新，请同步后再选择信号点")
                        if signature != self.store._signature(state["code"]):
                            raise PaperConflict("源数据已变化，请开始新练习后再选择信号点")
                        connection.execute("INSERT INTO paper_signal_requests VALUES (?,?,?,?)",
                                           (account_id, request_id, payload, _json(proposed)))
                        plan = proposed
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
        # A recorded plan survives job eviction and server restarts. Creation
        # independently verifies the historical event on its immutable snapshot.
        creation_id = "signal_" + hashlib.sha256((account_id + ":" + request_id).encode("utf-8")).hexdigest()
        signal = plan["signal"]
        result = self.store.create(code=signal["code"], start_time=signal["signal_time"],
                                   initial_cash=plan["initial_cash"], t_plus_one=plan["t_plus_one"],
                                   request_id=creation_id, signal=signal)
        result["navigation"] = plan["navigation"]
        return result
