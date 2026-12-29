"""15-minute input, independent bars and navigation through the full catalogue."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.data import Repository
from app.main import create_app


class IntradayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.daily = self.root / "daily"
        self.first, self.second = self.root / "first", self.root / "second"
        self.ticks = self.root / "ticks"
        for path in (self.daily, self.first, self.second, self.ticks):
            path.mkdir()
        self.settings = Settings(history_dirs=[self.daily], history_15m_dirs=[self.first, self.second],
                                 tick_root=self.ticks, cache_dir=self.root / "cache", index_refresh_seconds=0,
                                 daily_cache_size=2, kline_update_dir=self.root / "updates")
        self.repo = Repository(self.settings)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, directory, rows=None, code="002624", **metadata):
        doc = {"code": code, "name": "分钟股票", "period": "15m", "adjust": "none",
               "volume_unit": "share", "amount_unit": "yuan", "data": rows or []}
        doc.update(metadata)
        path = directory / (code + "_kline.json")
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8-sig")
        return path

    @staticmethod
    def bar(time, close=10, **kwargs):
        row = {"time": time, "day": int(time[:10].replace("-", "")), "open": 10,
               "high": max(12, close), "low": 9, "close": close, "volume": 12345,
               "amount": None, "source": "sina"}
        row.update(kwargs)
        return row

    def test_merge_by_full_timestamp_not_date_and_normalize_volume(self):
        early = self.bar("2025-09-01 09:30:00", 10, amount=123450)
        later = self.bar("2025-09-01 09:45:00", 11)
        self.write(self.first, [later, early])
        self.write(self.second, [self.bar("2025-09-02 09:45:00", 12), later])
        result = self.repo.klines("002624", "15m")
        self.assertEqual(len(result["rows"]), 3)
        self.assertEqual([row["time"] for row in result["rows"]], [early["time"], later["time"], "2025-09-02 09:45:00"])
        self.assertEqual(result["rows"][0]["volume"], 123.45)
        self.assertEqual(result["rows"][0]["amount"], 123450)
        self.assertIsNone(result["rows"][1]["amount"])
        self.assertEqual(result["price_basis"], "不复权")
        self.assertIsNone(result["rows"][0]["change"])
        self.assertEqual(result["rows"][1]["change"], 1)
        self.assertEqual(result["rows"][1]["change_pct"], 10)
        self.assertAlmostEqual(result["rows"][2]["change_pct"], 100 / 11)
        self.assertEqual(len(result["warnings"]), 1)

    def test_conflict_priority_diagnostics_and_mixed_adjustment(self):
        self.write(self.first, [self.bar("2025-09-01 09:45:00", 10)], auction_bar="09:30 auction")
        self.write(self.second, [self.bar("2025-09-01 09:45:00", 11),
                                 self.bar("2025-09-01 09:46:00"),
                                 self.bar("2025-09-01 10:00:00", day=20250902)], adjust="qfq")
        result = self.repo.intraday("002624")
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0]["close"], 11)
        self.assertTrue(any("冲突" in item for item in result["warnings"]))
        self.assertTrue(any("2 条非法" in item for item in result["warnings"]))
        self.assertTrue(any("09:30" in item for item in result["warnings"]))
        self.assertIn("未确认", result["price_basis"])

    def test_actual_0925_auction_is_preserved_without_relabeled_or_invented_bars(self):
        self.write(self.first, [self.bar("2025-09-01 09:25:00", 10),
                                self.bar("2025-09-01 09:30:00", 11),
                                self.bar("2025-09-01 09:45:00", 12),
                                self.bar("2025-09-02 09:45:00", 13),
                                self.bar("2025-09-02 09:25:01", 14),
                                self.bar("2025-09-02 10:25:00", 14)])
        result = self.repo.intraday("002624")
        self.assertEqual([row["time"] for row in result["rows"]], [
            "2025-09-01 09:25:00", "2025-09-01 09:30:00", "2025-09-01 09:45:00",
            "2025-09-02 09:45:00"])
        self.assertEqual([row["close"] for row in result["rows"]], [10, 11, 12, 13])
        self.assertTrue(any("2 条非法" in warning for warning in result["warnings"]))
        self.assertTrue(any("09:25" in warning for warning in result["warnings"]))

    def test_metadata_invalid_period_and_units_are_not_silently_assumed(self):
        for metadata in ({"volume_unit": "unknown"}, {"amount_unit": "wan"}, {"period": "d"}):
            with self.subTest(metadata=metadata):
                self.write(self.first, [self.bar("2025-09-01 09:45:00")], **metadata)
                with self.assertRaisesRegex(ValueError, "没有可用"):
                    Repository(self.settings).intraday("002624")
        self.write(self.first, [self.bar("2025-09-01 09:45:00", volume=12.5)], volume_unit="hand")
        self.assertEqual(self.repo.intraday("002624")["rows"][0]["volume"], 12.5)
        with self.assertRaises(ValueError):
            self.repo.klines("002624", "5m")

    def test_minute_cache_is_independent_refreshes_and_is_bounded(self):
        path = self.write(self.first, [self.bar("2025-09-01 09:45:00", 10)])
        result = self.repo.intraday("002624")
        result["rows"][0]["close"] = 999
        self.assertEqual(self.repo.intraday("002624")["rows"][0]["close"], 10)
        old = path.stat().st_mtime_ns
        self.write(self.first, [self.bar("2025-09-01 09:45:00", 11)])
        os.utime(path, ns=(old + 1000000, old + 1000000))
        self.assertEqual(self.repo.intraday("002624")["rows"][0]["close"], 11)
        for code in ("000001", "000002"):
            self.write(self.first, [self.bar("2025-09-01 09:45:00")], code=code)
            self.repo.intraday(code)
        self.assertEqual(len(self.repo._intraday_cache), 2)

    def test_catalogue_union_daily_name_priority_and_full_neighbors(self):
        for number in range(1, 65):
            self.write(self.first, code="%06d" % number)
        self.write(self.daily, code="000060", name="日线名称", period="d")
        self.write(self.daily, code="000100", name="只在日线", period="d")
        result = self.repo.neighbors("000060")
        self.assertEqual(result, {"previous": {"code": "000059", "name": "分钟股票"},
                                  "next": {"code": "000061", "name": "分钟股票"}, "index": 60, "total": 65})
        self.assertEqual(self.repo.stocks("000060")[0]["name"], "日线名称")
        self.assertIsNone(self.repo.neighbors("000001")["previous"])
        self.assertIsNone(self.repo.neighbors("000100")["next"])
        absent = self.repo.neighbors("000080")
        self.assertIsNone(absent["index"])
        self.assertEqual(absent["previous"]["code"], "000064")
        self.assertEqual(absent["next"]["code"], "000100")
        with self.assertRaises(ValueError):
            self.repo.neighbors("../bad")

    def test_http_period_filter_warmup_and_neighbor_contract(self):
        rows = [self.bar("2025-08-29 %s:00" % stamp, close=10 + i)
                for i, stamp in enumerate(("09:45", "10:00", "10:15", "10:30"))]
        rows += [self.bar("2025-09-01 09:30:00", 14), self.bar("2025-09-01 09:45:00", 15)]
        self.write(self.first, rows)
        self.write(self.first, code="002625")
        self.write(self.daily, [{"day": 20250901, "open": 10, "high": 11, "low": 9, "close": 10,
                                 "volume": 1, "amount_wan": 0.1}], period="d")
        with TestClient(create_app(self.settings, self.repo)) as client:
            response = client.get("/api/stocks/002624/klines?period=15m&start=2025-09-01&end=2025-09-01")
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(len(result["rows"]), 2)
            self.assertEqual(result["indicators"]["ma5"], [12, 13])
            self.assertEqual(result["rows"][0]["change"], 1)
            self.assertTrue(all(len(values) == 2 for values in result["indicators"].values()))
            daily = client.get("/api/stocks/002624/klines").json()
            self.assertEqual(daily["period"], "d")
            self.assertEqual(daily["rows"][0]["volume"], 1)
            self.assertNotIn("period", client.get("/api/stocks/002624/daily").json())
            self.assertEqual(client.get("/api/stocks/002624/klines?period=5m").status_code, 422)
            self.assertEqual(client.get("/api/stocks/002624/klines?period=15m&start=bad").status_code, 400)
            self.assertEqual(client.get("/api/stocks/999999/klines?period=15m").status_code, 404)
            neighbor = client.get("/api/stocks/002624/neighbors").json()
            self.assertEqual(neighbor["next"]["code"], "002625")

    def test_minute_config_relative_paths_and_source_protection(self):
        config = self.root / "config.json"
        config.write_text(json.dumps({"history_dirs": [], "history_15m_dirs": ["first", "second"],
                                      "tick_root": "ticks", "cache_dir": "cache", "kline_update_dir": "updates"}), encoding="utf-8")
        settings = load_settings(config)
        self.assertEqual(settings.history_15m_dirs, [self.first, self.second])
        with self.assertRaisesRegex(ValueError, "源数据目录"):
            Settings(history_dirs=[], history_15m_dirs=[self.first], tick_root=self.ticks,
                     cache_dir=self.first / "cache", kline_update_dir=self.root / "updates")
        config.write_text('{"history_15m_dirs": "bad"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "目录列表"):
            load_settings(config)


if __name__ == "__main__":
    unittest.main()
