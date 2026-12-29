"""Small source fixtures cover ordering, encodings, diagnostics and invalidation."""
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app.config import Settings, load_settings
from app.data import Repository


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.first, self.second, self.tick = [self.root / name for name in ("first", "second", "ticks")]
        for path in (self.first, self.second, self.tick):
            path.mkdir()
        self.settings = Settings(history_dirs=[self.first, self.second], history_15m_dirs=[], tick_root=self.tick,
                                 cache_dir=self.root / "cache", index_refresh_seconds=0,
                                 kline_update_dir=self.root / "updates",
                                 daily_cache_size=2, tick_cache_size=2)
        self.repo = Repository(self.settings)

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def row(day, close=11, **changes):
        result = {"day": day, "open": 10, "high": 12, "low": 9, "close": close,
                  "volume": 20, "amount_wan": "2.001", "change": 1,
                  "change_pct": "10.00%", "turnover_pct": "2.50%"}
        result.update(changes)
        return result

    def history(self, directory, rows, code="002624", name="测试股票"):
        path = directory / (code + "_kline.json")
        path.write_text(json.dumps({"code": code, "name": name, "data": rows}, ensure_ascii=False), encoding="utf-8-sig")
        return path

    def zip(self, day="20250901", body=None, code="002624", encoding="utf-8-sig", nested=False):
        if body is None:
            body = "2025-09-01 09:30:00,10,2,买盘\n2025-09-01 15:00:00,11,3,卖盘\n"
        path = self.tick / (day + ".zip")
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(("export/" if nested else "") + code + ".csv",
                             ("时间,成交价,手数,买卖方向\n" + body).encode(encoding))
        return path

    def test_daily_merge_order_units_duplicates_and_conflicts(self):
        first = self.row(20250901)
        self.history(self.first, [first, self.row(20250829)])
        self.history(self.second, [self.row(20250902), first, self.row(20250829, close=10)])
        result = self.repo.daily("002624")
        self.assertEqual([row["date"] for row in result["rows"]], ["2025-08-29", "2025-09-01", "2025-09-02"])
        self.assertEqual(result["rows"][0]["close"], 10)
        self.assertEqual(result["rows"][1]["amount"], 20010)
        self.assertEqual(result["rows"][1]["change_pct"], 10)
        self.assertEqual(result["rows"][1]["volume"], 20)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("冲突", result["warnings"][0])
        self.assertIn(str(self.second), result["warnings"][0])

    def test_daily_skips_bad_price_date_volume_and_keeps_null_amount(self):
        self.history(self.first, [self.row(20250901, amount_wan="NaN"), self.row(20250230),
                                  self.row(20250902, close="inf"), self.row(20250903, volume=-1),
                                  self.row(20250904, high=1)])
        result = self.repo.daily("002624")
        self.assertEqual(len(result["rows"]), 1)
        self.assertIsNone(result["rows"][0]["amount"])
        self.assertIn("4", " ".join(result["warnings"]))
        json.dumps(result, allow_nan=False)

    def test_daily_cache_refresh_and_returned_results_are_independent(self):
        path = self.history(self.first, [self.row(20250901)])
        before = self.repo.daily("002624")
        before["rows"][0]["close"] = 999
        self.assertEqual(self.repo.daily("002624")["rows"][0]["close"], 11)
        stamp = path.stat().st_mtime_ns
        self.history(self.first, [self.row(20250901, close=10)])
        os.utime(path, ns=(stamp + 1000000, stamp + 1000000))
        self.assertEqual(self.repo.daily("002624")["rows"][0]["close"], 10)

    def test_stock_search_reads_only_prefix_and_persists_names(self):
        path = self.first / "002624_kline.json"
        # Deliberately invalid trailing JSON: indexing must not parse full data.
        path.write_text('{"code":"002624","name":"完美世界","data":[' + " " * 5000, encoding="utf-8")
        self.assertEqual(self.repo.stocks("完美"), [{"code": "002624", "name": "完美世界"}])
        self.assertTrue((self.settings.cache_dir / "stocks-index-v1.json").is_file())
        fresh = Repository(self.settings)
        original_open = Path.open
        def guarded_open(instance, *args, **kwargs):
            if instance.name == "002624_kline.json":
                self.fail("unchanged stock metadata should use the disk index")
            return original_open(instance, *args, **kwargs)
        with patch.object(Path, "open", guarded_open):
            self.assertEqual(fresh.stocks("002"), [{"code": "002624", "name": "完美世界"}])
        path.write_text('{"code":"002624","name":"新名称","data":[]}', encoding="utf-8")
        self.assertEqual(self.repo.stocks("新名称")[0]["name"], "新名称")

    def test_candidates_do_not_open_zip_and_missing_stock_is_checked_on_load(self):
        self.zip(code="000001")
        with patch("app.data.zipfile.ZipFile", side_effect=AssertionError("candidate scan opened zip")):
            result = self.repo.replay_dates("002624")
        self.assertEqual(result["dates"], ["2025-09-01"])
        self.assertFalse(result["verified"])
        with self.assertRaisesRegex(FileNotFoundError, "002624"):
            self.repo.ticks("002624", "2025-09-01")

    def test_ticks_stable_same_second_preserved_and_encoding(self):
        body = "2025-09-01 09:30:03,10.2,3,卖盘\n2025-09-01 09:30:00,10.1,1,买盘\n2025-09-01 09:30:00,10.1,1,买盘\n"
        for encoding in ("utf-8-sig", "gbk"):
            with self.subTest(encoding=encoding):
                self.zip(body=body, encoding=encoding, nested=True)
                result = Repository(self.settings).ticks("002624", "2025-09-01")
                self.assertEqual([row["sequence"] for row in result["ticks"]], [1, 2, 0])
                self.assertEqual([row["side"] for row in result["ticks"]], ["buy", "buy", "sell"])
                self.assertEqual(sum(row["volume"] for row in result["ticks"]), 5)
                self.assertEqual(result["ticks"][0]["seconds"], 34200)

    def test_ticks_invalid_rows_diagnostics_and_unknown_direction(self):
        self.zip(body="2025-09-01 09:30:00,10,2,未知\n2025-09-02 09:30:00,10,1,买盘\n09:31:00,NaN,2,买盘\n25:00:00,10,1,卖盘\n09:32:00,10,-2,买盘\n")
        result = self.repo.ticks("002624", "2025-09-01")
        self.assertEqual(len(result["ticks"]), 1)
        self.assertEqual(result["ticks"][0]["side"], "neutral")
        self.assertTrue(any("4 条非法" in text for text in result["warnings"]))
        self.assertTrue(any("方向未知" in text for text in result["warnings"]))
        json.dumps(result, allow_nan=False)

    def test_empty_or_corrupt_csv_and_corrupt_zip_are_readable_errors(self):
        self.zip(body="")
        with self.assertRaisesRegex(ValueError, "没有有效记录"):
            self.repo.ticks("002624", "2025-09-01")
        path = self.tick / "20250901.zip"
        path.write_bytes(b"not a zip")
        with self.assertRaisesRegex(ValueError, "ZIP"):
            self.repo.ticks("002624", "2025-09-01")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("002624.csv", b"time,price\n09:30:00,10\n")
        with self.assertRaisesRegex(ValueError, "缺少字段"):
            self.repo.ticks("002624", "2025-09-01")

    def test_tick_cache_refresh_and_capacity(self):
        path = self.zip()
        original = self.repo.ticks("002624", "2025-09-01")
        original["ticks"][0]["price"] = 123
        self.assertEqual(self.repo.ticks("002624", "2025-09-01")["ticks"][0]["price"], 10)
        stamp = path.stat().st_mtime_ns
        self.zip(body="09:30:00,12,7,中性盘\n")
        os.utime(path, ns=(stamp + 1000000, stamp + 1000000))
        self.assertEqual(self.repo.ticks("002624", "2025-09-01")["ticks"][0]["price"], 12)
        for day in ("20250902", "20250903"):
            self.zip(day=day, body="09:30:00,12,7,中性盘\n")
            self.repo.ticks("002624", day[:4] + "-" + day[4:6] + "-" + day[6:])
        self.assertEqual(len(self.repo._tick_cache), 2)

    def test_reject_path_and_calendar_inputs(self):
        for code in ("../002624", "002624.csv", "１２３４５６", 2624, "000001/.."):
            for method in (self.repo.daily, self.repo.replay_dates):
                with self.subTest(code=code, method=method.__name__), self.assertRaises(ValueError):
                    method(code)
        for day in ("20250230", "2025-02-30", "../2025-01-01", "2025-1-1"):
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.repo.ticks("002624", day)

    def test_missing_data_and_invalid_history_report_errors(self):
        with self.assertRaises(FileNotFoundError):
            self.repo.daily("002624")
        with self.assertRaises(FileNotFoundError):
            self.repo.ticks("002624", "2025-09-01")
        self.history(self.first, [])
        with self.assertRaisesRegex(ValueError, "没有可用"):
            self.repo.daily("002624")

    def test_config_relative_paths_and_validation(self):
        path = self.root / "config.json"
        path.write_text(json.dumps({"history_dirs": ["first", "second"], "tick_root": "ticks", "cache_dir": "cache", "port": 9999,
                                   "kline_update_dir": "updates"}), encoding="utf-8")
        settings = load_settings(path)
        self.assertEqual(settings.history_dirs, [self.first, self.second])
        self.assertEqual(settings.tick_root, self.tick)
        self.assertEqual(settings.port, 9999)
        with self.assertRaises(FileNotFoundError):
            load_settings(self.root / "absent.json")
        path.write_text('{"history_dirs": "bad"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "目录列表"):
            load_settings(path)
        with self.assertRaises(ValueError):
            Settings(port=0, kline_update_dir=self.root / "updates")

    def test_config_bad_types_and_nonlocal_host_are_readable_errors(self):
        path = self.root / "invalid-config.json"
        for values in ({"host": None}, {"host": ["127.0.0.1"]}, {"host": 123},
                       {"host": "0.0.0.0"}, {"host": "192.168.1.2"},
                       {"tick_root": 42}, {"cache_dir": {}}, {"history_dirs": [None]},
                       {"port": "8765"}, {"index_refresh_seconds": True}):
            with self.subTest(values=values):
                path.write_text(json.dumps(values), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_settings(path)
        for values in ({"history_dirs": None}, {"tick_root": None}, {"cache_dir": []}):
            with self.subTest(direct=values), self.assertRaises(ValueError):
                Settings(**values, kline_update_dir=self.root / "updates")
        for host in ("127.0.0.1", "localhost"):
            self.assertEqual(Settings(host=host, kline_update_dir=self.root / "updates").host, host)
        with self.assertRaises(ValueError):
            load_settings(123)

    def test_cache_cannot_write_inside_any_source_directory(self):
        for cache in (self.first, self.first / "cache", self.tick, self.tick / "sub" / "cache"):
            with self.subTest(cache=cache), self.assertRaisesRegex(ValueError, "源数据目录"):
                Settings(history_dirs=[self.first], tick_root=self.tick, cache_dir=cache,
                         kline_update_dir=self.root / "updates")
        # A similarly named sibling is not a child of the source directory.
        accepted = Settings(history_dirs=[self.first], tick_root=self.tick, cache_dir=self.root / "ticks-cache",
                            kline_update_dir=self.root / "updates")
        self.assertEqual(accepted.cache_dir, self.root / "ticks-cache")


if __name__ == "__main__":
    unittest.main()
