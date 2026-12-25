"""Durable navigation between independent paper accounts at the same timestamp."""
import hashlib
import json

from .data import validate_code
from .paper import PaperConflict, _id, _json


class PaperNavigator:
    def __init__(self, store, repository):
        self.store = store
        self.repository = repository
        with store._connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS paper_switches (
                account_id TEXT NOT NULL, request_id TEXT NOT NULL,
                payload TEXT NOT NULL, plan TEXT NOT NULL,
                PRIMARY KEY(account_id, request_id))""")

    @staticmethod
    def _existing(connection, account_id, request_id, payload):
        row = connection.execute("SELECT payload,plan FROM paper_switches WHERE account_id=? AND request_id=?",
                                 (account_id, request_id)).fetchone()
        if row is None:
            return None
        if row["payload"] != payload:
            raise PaperConflict("同一请求编号不能用于不同的切股参数")
        return json.loads(row["plan"])

    def _target(self, frame, direction, code, codes):
        if code:
            if code == frame["code"]:
                raise ValueError("当前已是这支股票")
            candidates = [{"code": code}]
        else:
            catalog = self.repository.catalog() if codes is None else [{"code": item} for item in sorted(codes)]
            if codes is not None and frame["code"] not in codes:
                candidates = catalog if direction == "next" else list(reversed(catalog))
            elif direction == "next":
                candidates = [item for item in catalog if item["code"] > frame["code"]]
            else:
                candidates = list(reversed([item for item in catalog if item["code"] < frame["code"]]))
        skipped = 0
        for candidate in candidates:
            try:
                rows = self.repository.intraday(candidate["code"])["rows"]
                present = any(row.get("time") == frame["time"] for row in rows)
            except (FileNotFoundError, ValueError, OSError):
                present = False
            if present:
                return candidate["code"], skipped
            if code:
                raise ValueError("该股票在 " + frame["time"] + " 没有可用阶段，请选择其他股票；原练习已保留")
            skipped += 1
        raise ValueError("这个方向没有更多在当前时点有数据的股票（已跳过 %d 支）；原练习已保留" % skipped)

    def switch(self, account_id, expected_version, request_id, direction=None, code=None, codes=None):
        _id(account_id)
        _id(request_id, "请求编号")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("账户版本必须是非负整数")
        if (direction is None) == (code is None):
            raise ValueError("请指定切股方向或目标股票，不能同时指定")
        if direction is not None and direction not in ("next", "previous"):
            raise ValueError("切股方向须为 next 或 previous")
        if code is not None:
            validate_code(code)
        if codes is not None:
            if direction is None or not isinstance(codes, list) or not 1 <= len(codes) <= 10000:
                raise ValueError("筛选股票列表须与方向一起提供，且包含 1 至 10000 支股票")
            for item in codes:
                validate_code(item)
            if len(set(codes)) != len(codes):
                raise ValueError("筛选股票列表不能包含重复代码")
        parameters = {"expected_version": expected_version, "direction": direction, "code": code}
        if codes is not None:
            parameters["codes"] = codes
        payload = _json(parameters)
        with self.store._connection() as connection:
            plan = self._existing(connection, account_id, request_id, payload)
        if plan is None:
            frame = self.store.get(account_id)
            if frame["version"] != expected_version:
                raise PaperConflict("账户已在其他页面更新，请同步后再切换股票")
            if frame["source_changed"]:
                raise PaperConflict("源数据已变化，请开始新练习后再切换股票")
            target_code, skipped = self._target(frame, direction, code, codes)
            proposed = {"code": target_code, "start_time": frame["time"],
                        "initial_cash": frame["initial_cash"], "t_plus_one": frame["rules"]["t_plus_one"],
                        "navigation": {"from_code": frame["code"], "skipped": skipped}}
            # Persist the selected code and original timestamp before creation.
            # A crash/retry will resume this plan, even if the source later advances.
            with self.store._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    plan = self._existing(connection, account_id, request_id, payload)
                    if plan is None:
                        state, _, signature = self.store._load(connection, account_id)
                        if state["version"] != expected_version:
                            raise PaperConflict("账户已在其他页面更新，请同步后再切换股票")
                        if signature != self.store._signature(state["code"]):
                            raise PaperConflict("源数据已变化，请开始新练习后再切换股票")
                        connection.execute("INSERT INTO paper_switches VALUES (?,?,?,?)",
                                           (account_id, request_id, payload, _json(proposed)))
                        plan = proposed
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
        # PaperStore.create already deduplicates durable creations, including
        # concurrent calls and retries after the response was lost.
        creation_id = "switch_" + hashlib.sha256((account_id + ":" + request_id).encode("utf-8")).hexdigest()
        result = self.store.create(code=plan["code"], start_time=plan["start_time"],
                                   initial_cash=plan["initial_cash"], t_plus_one=plan["t_plus_one"],
                                   request_id=creation_id)
        result["navigation"] = plan["navigation"]
        return result
