"""Exercise actual HTTP validation, replay isolation and historical endpoints."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


class FakeRepository:
    def __init__(self):
        self.rows = [
            {"date": "2025-08-29", "open": 10, "high": 10, "low": 10, "close": 10,
             "volume": 10, "amount": 10000, "change": 0, "change_pct": 0, "turnover_pct": 0},
            {"date": "2025-09-01", "open": 10, "high": 12, "low": 9, "close": 12,
             "volume": 6, "amount": 6600, "change": 2, "change_pct": 20, "turnover_pct": 0},
        ]

    def stocks(self, query="", limit=50):
        return [{"code": "002624", "name": "测试股票"}][:limit]

    def daily(self, code):
        if code != "002624":
            raise FileNotFoundError("股票不存在")
        return {"code": code, "name": "测试股票", "rows": self.rows, "warnings": []}

    def replay_dates(self, code):
        return {"dates": ["2025-09-01"], "verified": False}

    def ticks(self, code, date):
        if date != "2025-09-01":
            raise FileNotFoundError("该日没有成交文件")
        return {"ticks": [
            {"time": "09:25:00", "seconds": 33900, "price": 10, "volume": 1, "side": "neutral", "sequence": 0},
            {"time": "09:30:00", "seconds": 34200, "price": 11, "volume": 2, "side": "buy", "sequence": 1},
            {"time": "15:00:00", "seconds": 54000, "price": 12, "volume": 3, "side": "sell", "sequence": 2},
        ], "warnings": [], "source": "test"}


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        history, ticks = root / "history", root / "ticks"
        history.mkdir()
        ticks.mkdir()
        settings = Settings(history_dirs=[history], history_15m_dirs=[], tick_root=ticks, cache_dir=root / "cache")
        self.client = TestClient(create_app(settings, FakeRepository()))

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def new_session(self):
        response = self.client.post("/api/replays", json={"code": "002624", "date": "2025-09-01"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_daily_slice_preserves_indicator_alignment(self):
        result = self.client.get("/api/stocks/002624/daily?start=2025-09-01").json()
        self.assertEqual(len(result["rows"]), 1)
        self.assertTrue(all(len(values) == 1 for values in result["indicators"].values()))
        self.assertEqual(self.client.get("/api/stocks/002624/daily?start=bad").status_code, 400)

    def test_replay_prefix_and_end_comparison_and_reset(self):
        initial = self.new_session()
        self.assertEqual(initial["cursor"], 0)
        self.assertEqual(initial["points"], [])
        self.assertIsNone(initial["comparison"])
        url = "/api/replays/{}/control".format(initial["id"])
        partial = self.client.post(url, json={"action": "seek", "value": "09:30:00"}).json()
        self.assertEqual(partial["cursor"], 2)
        self.assertEqual(partial["summary"]["high"], 11)
        self.assertIsNone(partial["comparison"])
        self.assertTrue(all(point["time"] <= "09:30:00" for point in partial["points"]))
        ended = self.client.post(url, json={"action": "end"}).json()
        self.assertEqual(ended["summary"]["volume"], 6)
        self.assertEqual(ended["summary"]["amount"], 6800)
        self.assertIsNotNone(ended["comparison"])
        reset = self.client.post(url, json={"action": "reset"}).json()
        self.assertEqual(reset["points"], [])
        self.assertIsNone(reset["comparison"])

    def test_sessions_are_isolated_and_deleted(self):
        first, second = self.new_session(), self.new_session()
        self.client.post("/api/replays/{}/control".format(first["id"]), json={"action": "end"})
        result = self.client.get("/api/replays/{}/frame".format(second["id"])).json()
        self.assertEqual(result["cursor"], 0)
        self.client.delete("/api/replays/{}".format(first["id"]))
        self.assertEqual(self.client.get("/api/replays/{}/frame".format(first["id"])).status_code, 404)

    def test_validation_and_missing_data(self):
        for payload in ({"code": "../bad", "date": "2025-09-01"},
                        {"code": "002624", "date": "2025-02-30"}):
            self.assertEqual(self.client.post("/api/replays", json=payload).status_code, 422)
        self.assertEqual(self.client.post("/api/replays", json={"code": "002624", "date": "2025-09-02"}).status_code, 404)
        initial = self.new_session()
        url = "/api/replays/{}/control".format(initial["id"])
        self.assertEqual(self.client.post(url, json={"action": "unknown"}).status_code, 422)
        self.assertEqual(self.client.post(url, json={"action": "seek", "value": "invalid"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"action": "speed", "value": 0}).status_code, 400)

    def test_local_origin_and_no_cache(self):
        response = self.client.post("/api/replays", json={"code": "002624", "date": "2025-09-01"},
                                    headers={"Origin": "https://example.com"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get("/api/status").headers["cache-control"], "no-store")

    def test_analysis01_fixed_report_and_clear_missing_page(self):
        path = Path(self.temp.name) / "report.html"
        with patch("app.main.ANALYSIS01_REPORT", path):
            missing = self.client.get("/analysis01")
            self.assertEqual(missing.status_code, 404)
            self.assertIn("报告尚未生成", missing.text)
            path.write_text('<!doctype html><title>分析 1</title><p>固定结果</p>', encoding="utf-8")
            response = self.client.get("/analysis01?path=../config.json")
            self.assertEqual(response.status_code, 200)
            self.assertIn("固定结果", response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertTrue(response.headers["content-type"].startswith("text/html"))

    def test_tick_only_replay_without_usable_daily_history(self):
        repository = self.client.app.state.repository
        for error in (FileNotFoundError("未找到日 K 数据"), ValueError("没有有效日 K 记录")):
            with self.subTest(error=type(error).__name__):
                with patch.object(repository, "daily", side_effect=error):
                    initial = self.new_session()
                    self.assertEqual(initial["name"], "002624")
                    self.assertIsNone(initial["reference"])
                    self.assertTrue(any("日 K 数据不可用" in warning for warning in initial["warnings"]))
                    url = "/api/replays/{}/control".format(initial["id"])
                    ended = self.client.post(url, json={"action": "end"}).json()
                    self.assertEqual(ended["summary"]["volume"], 6)
                    self.assertEqual(ended["summary"]["close"], 12)
                    self.assertIsNone(ended["summary"]["change_pct"])
                    self.assertIsNone(ended["comparison"])
                    missing_ticks = self.client.post("/api/replays", json={"code": "002624", "date": "2025-09-02"})
                    self.assertEqual(missing_ticks.status_code, 404)

    def test_control_value_types_and_extreme_integer_are_client_errors(self):
        initial = self.new_session()
        url = "/api/replays/{}/control".format(initial["id"])
        invalid_values = [None, True, "1", [], {}, [1], {"value": 1}]
        cases = [(action, value) for action in ("speed", "step", "progress") for value in invalid_values]
        cases += [("seek", value) for value in (None, True, 1, [], {})]
        cases += [("progress", 10 ** 400), ("progress", -(10 ** 400))]
        for action, value in cases:
            with self.subTest(action=action, value_type=type(value).__name__):
                response = self.client.post(url, json={"action": action, "value": value})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIsInstance(response.json()["detail"], str)
                after = self.client.get("/api/replays/{}/frame".format(initial["id"])).json()
                self.assertEqual(after["version"], initial["version"])
                self.assertEqual(after["cursor"], 0)
                self.assertEqual(after["status"], "paused")
                self.assertEqual(after["summary"], initial["summary"])


if __name__ == "__main__":
    unittest.main()
