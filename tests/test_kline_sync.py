"""Incremental synchronization must publish daily and minute history together."""
import copy
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings
from app.data import Repository
from app.kline_update import KlineUpdateService, UpdateCancelled, atomic_json
from app.main import create_app


SLOTS = ["09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
         "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00"]
READY = {"project_available": True, "dependencies": {
    period: {"available": True, "message": "测试提供者"} for period in ("d", "15m")}}


def daily_row(day, close=11):
    return {"day": int(day.replace("-", "")), "open": 10, "high": max(12, close),
            "low": 9, "close": close, "volume": 1600, "amount_wan": 160}


def minute_rows(day, slots=None, close=11):
    return [{"day": int(day.replace("-", "")), "time": day + " " + slot + ":00",
             "open": 10, "high": max(12, close), "low": 9, "close": close,
             "volume": 10000, "amount": None} for slot in (SLOTS if slots is None else slots)]


def document(code, period, rows, available_start="2025-08-29 09:45:00", available_end="2025-09-03 15:00:00"):
    result = {"code": code, "name": "同步测试股票", "period": period,
              "source": "sohu" if period == "d" else "sina", "adjust": "unknown",
              "volume_unit": "hand" if period == "d" else "share",
              "amount_unit": "wan_yuan" if period == "d" else "yuan", "data": rows}
    if period == "15m":
        result["coverage"] = {"mode": "latest_window", "requested_bars": len(rows),
                              "returned_bars": len(rows), "available_start": available_start,
                              "available_end": available_end, "selected_bars": len(rows)}
    return result


class SyncFixtures(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.history, self.minutes = self.root / "daily", self.root / "minute"
        self.history.mkdir()
        self.minutes.mkdir()
        self.settings = Settings(history_dirs=[self.history], history_15m_dirs=[self.minutes],
                                 tick_root=self.root / "ticks", cache_dir=self.root / "cache",
                                 paper_db=self.root / "paper.sqlite3",
                                 kline_project_dir=self.root / "provider", kline_python=Path(sys.executable),
                                 kline_update_dir=self.root / "updates", index_refresh_seconds=3600)
        self.repo = Repository(self.settings)
        self.services = []
        self.seed("000001")

    def tearDown(self):
        for service in self.services:
            service.close()
        self.temporary.cleanup()

    def seed(self, code, daily_dates=("2025-08-29", "2025-09-01"),
             minute_dates=("2025-08-29", "2025-09-01"), partial=None):
        atomic_json(self.history / (code + "_kline.json"),
                    document(code, "d", [daily_row(day) for day in daily_dates]))
        rows = [row for day in minute_dates for row in minute_rows(day)]
        if partial:
            rows.extend(minute_rows(partial, SLOTS[:4]))
        atomic_json(self.minutes / (code + "_kline.json"), document(code, "15m", rows))
        self.repo.refresh()

    def service(self, fetcher):
        service = KlineUpdateService(self.settings, self.repo, fetcher)
        service.check = lambda: copy.deepcopy(READY)
        self.services.append(service)
        return service

    def finish(self, service, job):
        service.thread.join(timeout=8)
        self.assertFalse(service.thread.is_alive(), "Fake sync worker did not finish")
        return service.get(job["id"])

    @staticmethod
    def complete_fetch(code, period, start, end, cancel):
        days = [day for day in ("2025-08-29", "2025-09-01", "2025-09-02", "2025-09-03") if start <= day <= end]
        rows = [daily_row(day) for day in days] if period == "d" else [row for day in days for row in minute_rows(day)]
        return document(code, period, rows)

    @staticmethod
    def start(service, codes=None, target="2025-09-03"):
        return service.start_sync(scope="selected", codes=codes or ["000001"], target_date=target)

    def tails(self, code="000001"):
        return (self.repo.daily(code)["rows"][-1]["date"], self.repo.intraday(code)["rows"][-1]["time"])

    def update_bytes(self, code="000001"):
        result = {}
        for period in ("d", "15m"):
            path = self.settings.kline_update_dir / period / (code + "_kline.json")
            result[period] = path.read_bytes() if path.exists() else None
        return result


class IncrementalSyncTests(SyncFixtures):
    def test_missing_period_bootstrap_checks_existing_other_history_over_full_range(self):
        target = "2025-09-03"
        bootstrap = "2025-08-04"
        dates = (bootstrap, "2025-08-29", "2025-09-01", "2025-09-02", target)
        for missing in ("d", "15m"):
            with self.subTest(missing=missing):
                code = "000002" if missing == "d" else "000003"
                self.seed(code, daily_dates=dates, minute_dates=dates)
                absent = (self.history if missing == "d" else self.minutes) / (code + "_kline.json")
                absent.unlink()
                self.repo.refresh()
                calls = []

                def fetch(code, period, start, end, cancel):
                    calls.append((period, start, end))
                    selected = [day for day in dates if start <= day <= end]
                    rows = [daily_row(day) for day in selected] if period == "d" else [
                        row for day in selected for row in minute_rows(day)]
                    return document(code, period, rows, available_start=bootstrap + " 09:45:00")

                service = self.service(fetch)
                result = self.finish(service, self.start(service, codes=[code], target=target))
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(calls, [(missing, bootstrap, target)])
                self.assertEqual([row["date"] for row in self.repo.daily(code)["rows"]], list(dates))
                self.assertEqual(len(self.repo.intraday(code)["rows"]), len(dates) * 16)
                self.assertEqual(service.positions.snapshot(code)["synced_through"], target)
                self.assertFalse(absent.exists(), "Sync must write only its owned overlay")
                service.close()

    def test_all_scope_immediately_includes_external_stock_added_after_catalog_cache(self):
        service = self.service(self.complete_fetch)
        self.assertEqual([item["code"] for item in service._catalog()], ["000001"])
        self.assertEqual([item["code"] for item in self.repo.catalog()], ["000001"])
        # Simulate another local importer: do not call repo.refresh here.
        atomic_json(self.history / "000002_kline.json", document("000002", "d", [daily_row("2025-09-01")]))
        atomic_json(self.minutes / "000002_kline.json", document("000002", "15m", minute_rows("2025-09-01")))
        job = service.start_sync(scope="all", target_date="2025-09-03")
        result = self.finish(service, job)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["total"], 2)
        self.assertEqual({row["code"] for row in result["results"]}, {"000001", "000002"})
        self.assertEqual(self.tails("000002"), ("2025-09-03", "2025-09-03 15:00:00"))

    def test_rolled_back_journal_with_already_cleaned_backups_can_restart(self):
        directory = self.settings.kline_update_dir / "transactions" / "pair-cleanup-interrupted"
        for period in ("d", "15m"):
            rows = [daily_row("2025-09-01")] if period == "d" else minute_rows("2025-09-01")
            atomic_json(self.settings.kline_update_dir / period / "000001_kline.json",
                        document("000001", period, rows))
        atomic_json(directory / "journal.json", {"code": "000001", "changed": ["d", "15m"],
                    "existed": {"d": True, "15m": True}, "phase": "rolled_back"})
        before = self.update_bytes()
        self.service(self.complete_fetch)
        self.assertEqual(self.update_bytes(), before)
        self.assertFalse(directory.exists())
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))

    def test_failed_rollback_preserves_journal_blocks_reads_and_stops_next_stock(self):
        self.seed("000002")
        for period in ("d", "15m"):
            rows = [daily_row("2025-09-01")] if period == "d" else minute_rows("2025-09-01")
            atomic_json(self.settings.kline_update_dir / period / "000001_kline.json",
                        document("000001", period, rows))
        before, calls = self.update_bytes(), []

        def fetch(code, period, start, end, cancel):
            calls.append((code, period))
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        replace = os.replace
        minute_output = self.settings.kline_update_dir / "15m" / "000001_kline.json"

        def fail_second(source, destination):
            if Path(destination) == minute_output:
                raise OSError("第二个文件写入失败")
            return replace(source, destination)

        with patch("app.kline_sync.os.replace", side_effect=fail_second), \
                patch("app.kline_sync._rollback", side_effect=OSError("磁盘暂时不可写，回滚失败")):
            result = self.finish(service, self.start(service, codes=["000001", "000002"]))
        self.assertEqual(result["status"], "failed", result)
        self.assertTrue(result["recovery_failed"])
        self.assertEqual(result["processed"], 1)
        self.assertEqual(calls, [("000001", "d"), ("000001", "15m")])
        journals = list((self.settings.kline_update_dir / "transactions").glob("pair-*/journal.json"))
        self.assertEqual(len(journals), 1)
        self.assertEqual(json.loads(journals[0].read_text(encoding="utf-8"))["phase"], "prepared")
        self.assertTrue((journals[0].parent / "d.before.json").exists())
        self.assertTrue((journals[0].parent / "15m.before.json").exists())
        with self.assertRaisesRegex(ValueError, "事务待恢复"):
            self.repo.daily("000001")
        with self.assertRaisesRegex(ValueError, "事务待恢复"):
            self.repo.intraday("000001")
        self.assertEqual(self.tails("000002"), ("2025-09-01", "2025-09-01 15:00:00"))
        service.close()
        self.service(self.complete_fetch)
        self.assertEqual(self.update_bytes(), before)
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))

    def test_second_replacement_failure_rolls_back_both_existing_outputs(self):
        for period in ("d", "15m"):
            rows = [daily_row("2025-09-01")] if period == "d" else minute_rows("2025-09-01")
            atomic_json(self.settings.kline_update_dir / period / "000001_kline.json", document("000001", period, rows))
        before = self.update_bytes()
        service = self.service(self.complete_fetch)
        replace = os.replace
        failure = {"injected": False}
        minute_output = self.settings.kline_update_dir / "15m" / "000001_kline.json"

        def fail_second(source, destination):
            if Path(destination) == minute_output and not failure["injected"]:
                failure["injected"] = True
                raise OSError("模拟第二个文件替换失败")
            return replace(source, destination)

        with patch("app.kline_sync.os.replace", side_effect=fail_second):
            result = self.finish(service, self.start(service))
        self.assertTrue(failure["injected"])
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["succeeded"], 0)
        self.assertEqual(self.update_bytes(), before)
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))
        self.assertEqual(list((self.settings.kline_update_dir / "transactions").glob("pair-*")), [])
        self.assertFalse((self.settings.kline_update_dir / "sync_state" / "000001.json").exists())

    def test_startup_recovers_prepared_pair_before_any_chart_reads(self):
        directory = self.settings.kline_update_dir / "transactions" / "pair-crashed"
        for period in ("d", "15m"):
            rows = [daily_row("2025-09-01")] if period == "d" else minute_rows("2025-09-01")
            original = document("000001", period, rows)
            atomic_json(self.settings.kline_update_dir / period / "000001_kline.json", original)
            atomic_json(directory / (period + ".before.json"), original)
        expected = self.update_bytes()
        atomic_json(directory / "journal.json", {"code": "000001", "changed": ["d", "15m"],
                    "existed": {"d": True, "15m": True}, "phase": "prepared"})
        atomic_json(self.settings.kline_update_dir / "d" / "000001_kline.json",
                    document("000001", "d", [daily_row("2025-09-01"), daily_row("2025-09-02")]))
        self.assertNotEqual(self.update_bytes(), expected)
        self.service(self.complete_fetch)
        self.assertEqual(self.update_bytes(), expected)
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))
        self.assertFalse(directory.exists())

    def test_startup_recovery_removes_new_uncommitted_files_and_keeps_committed_pair(self):
        root = self.settings.kline_update_dir
        aborted = root / "transactions" / "pair-aborted"
        atomic_json(root / "d" / "000002_kline.json", document("000002", "d", [daily_row("2025-09-02")]))
        atomic_json(aborted / "journal.json", {"code": "000002", "changed": ["d", "15m"],
                    "existed": {"d": False, "15m": False}, "phase": "prepared"})
        committed = root / "transactions" / "pair-committed"
        for period in ("d", "15m"):
            rows = [daily_row("2025-09-02")] if period == "d" else minute_rows("2025-09-02")
            atomic_json(root / period / "000001_kline.json", document("000001", period, rows))
        atomic_json(committed / "journal.json", {"code": "000001", "changed": ["d", "15m"],
                    "existed": {"d": False, "15m": False}, "phase": "committed"})
        expected = self.update_bytes()
        self.service(self.complete_fetch)
        self.assertFalse((root / "d" / "000002_kline.json").exists())
        self.assertEqual(self.update_bytes(), expected)
        self.assertEqual(self.tails(), ("2025-09-02", "2025-09-02 15:00:00"))
        self.assertFalse(aborted.exists())
        self.assertFalse(committed.exists())

    def test_both_periods_advance_together_and_unchanged_target_uses_verified_cache(self):
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append((period, start, end))
            return self.complete_fetch(code, period, start, end, cancel)

        originals = {path: path.read_bytes() for path in [self.history / "000001_kline.json", self.minutes / "000001_kline.json"]}
        service = self.service(fetch)
        result = self.finish(service, self.start(service))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual((result["mode"], result["period"]), ("sync", "both"))
        self.assertEqual(self.tails(), ("2025-09-03", "2025-09-03 15:00:00"))
        snapshot = service.positions.snapshot("000001")
        self.assertEqual(snapshot["daily_latest"], "2025-09-03")
        self.assertEqual(snapshot["minute_latest"], "2025-09-03 15:00:00")
        self.assertEqual(snapshot["minute_complete_date"], "2025-09-03")
        self.assertEqual(snapshot["synced_through"], "2025-09-03")
        self.assertEqual({period for period, _, _ in calls}, {"d", "15m"})
        self.assertTrue(all("2025-08-29" < start <= "2025-09-01" and end == "2025-09-03" for _, start, end in calls))
        self.assertEqual(sum(period == "15m" for period, _, _ in calls), 1)
        before_calls = len(calls)
        again = self.finish(service, self.start(service))
        self.assertEqual(again["status"], "completed", again)
        self.assertEqual(calls[before_calls:], [])
        self.assertEqual(again["empty"], 1)
        self.assertEqual(service.positions.snapshot("000001")["synced_through"], "2025-09-03")
        self.assertEqual(len(self.repo.daily("000001")["rows"]), 4)
        self.assertEqual(len(self.repo.intraday("000001")["rows"]), 64)
        self.assertTrue(all(path.read_bytes() == original for path, original in originals.items()))

    def test_complete_historical_target_needs_no_download_without_sync_state(self):
        self.seed("000001", daily_dates=("2025-08-29", "2025-09-01", "2025-09-02", "2025-09-03"),
                  minute_dates=("2025-08-29", "2025-09-01", "2025-09-02", "2025-09-03"))
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append(period)
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        first = self.finish(service, self.start(service))
        self.assertEqual(first["status"], "completed", first)
        self.assertEqual(first["empty"], 1)
        self.assertEqual(calls, [])
        self.assertEqual(self.tails(), ("2025-09-03", "2025-09-03 15:00:00"))

    def test_daily_and_minute_ranges_start_from_their_own_latest_position(self):
        for leading in ("d", "15m"):
            with self.subTest(leading=leading):
                code = "000002" if leading == "d" else "000003"
                dates = ("2025-08-29", "2025-09-01", "2025-09-02")
                self.seed(code, daily_dates=dates if leading == "d" else dates[:-1],
                          minute_dates=dates if leading == "15m" else dates[:-1])
                calls = []

                def fetch(code, period, start, end, cancel):
                    calls.append((period, start, end))
                    return self.complete_fetch(code, period, start, end, cancel)

                service = self.service(fetch)
                result = self.finish(service, self.start(service, codes=[code]))
                self.assertEqual(result["status"], "completed", result)
                starts = {period: start for period, start, _ in calls}
                self.assertEqual(starts[leading], "2025-09-02")
                self.assertEqual(starts["15m" if leading == "d" else "d"], "2025-09-01")
                self.assertTrue(all(end == "2025-09-03" for _, _, end in calls))
                self.assertEqual(self.tails(code), ("2025-09-03", "2025-09-03 15:00:00"))
                service.close()

    def test_period_already_complete_through_historical_target_is_not_requested(self):
        dates = ("2025-08-29", "2025-09-01", "2025-09-02", "2025-09-03")
        for leading in ("d", "15m"):
            with self.subTest(leading=leading):
                code = "000002" if leading == "d" else "000003"
                self.seed(code, daily_dates=dates if leading == "d" else dates[:2],
                          minute_dates=dates if leading == "15m" else dates[:2])
                calls = []

                def fetch(code, period, start, end, cancel):
                    calls.append((period, start, end))
                    return self.complete_fetch(code, period, start, end, cancel)

                service = self.service(fetch)
                result = self.finish(service, self.start(service, codes=[code]))
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(calls, [("15m" if leading == "d" else "d", "2025-09-01", "2025-09-03")])
                self.assertEqual([row["date"] for row in self.repo.daily(code)["rows"]], list(dates))
                self.assertEqual(len(self.repo.intraday(code)["rows"]), 64)
                self.assertEqual(service.positions.snapshot(code)["synced_through"], "2025-09-03")
                service.close()

    def test_complete_current_day_without_success_state_still_rechecks_today_once(self):
        dates = ("2025-08-29", "2025-09-01", "2025-09-02", "2025-09-03")
        self.seed("000001", daily_dates=dates, minute_dates=dates)
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append((period, start, end))
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        with patch("app.kline_sync.china_today", return_value=datetime(2025, 9, 3).date()):
            first = self.finish(service, self.start(service))
            self.assertEqual(first["status"], "completed", first)
            self.assertEqual(calls, [("d", "2025-09-03", "2025-09-03"), ("15m", "2025-09-03", "2025-09-03")])
            second = self.finish(service, self.start(service))
            self.assertEqual(second["status"], "completed", second)
            self.assertEqual(second["empty"], 1)
            self.assertEqual(len(calls), 2)

    def test_both_providers_delayed_before_target_are_checked_again_for_same_target(self):
        delayed, calls = {"active": True}, []

        def fetch(code, period, start, end, cancel):
            calls.append(period)
            result = self.complete_fetch(code, period, start, end, cancel)
            if delayed["active"]:
                result["data"] = [row for row in result["data"] if row["day"] < 20250903]
                if period == "15m":
                    result["coverage"]["available_end"] = "2025-09-02 15:00:00"
            return result

        service = self.service(fetch)
        first = self.finish(service, self.start(service, target="2025-09-03"))
        self.assertEqual(first["status"], "completed", first)
        self.assertEqual(self.tails(), ("2025-09-02", "2025-09-02 15:00:00"))
        self.assertEqual(service.positions.snapshot("000001")["synced_through"], "2025-09-02")
        delayed["active"] = False
        second = self.finish(service, self.start(service, target="2025-09-03"))
        self.assertEqual(second["status"], "completed", second)
        self.assertEqual(calls, ["d", "15m", "d", "15m"])
        self.assertEqual(self.tails(), ("2025-09-03", "2025-09-03 15:00:00"))
        self.assertEqual(service.positions.snapshot("000001")["synced_through"], "2025-09-03")

    def test_second_provider_failure_never_commits_first_period_and_retry_is_sync(self):
        calls, fail = [], {"active": True}

        def fetch(code, period, start, end, cancel):
            calls.append(period)
            if period == "15m" and fail["active"]:
                raise OSError("新浪接口暂时离线")
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        before = self.update_bytes()
        job = self.finish(service, self.start(service))
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["succeeded"], 0)
        self.assertEqual(self.update_bytes(), before)
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))
        fail["active"] = False
        retry = self.finish(service, service.retry(job["id"]))
        self.assertEqual(retry["status"], "completed", retry)
        self.assertEqual((retry["mode"], retry["period"]), ("sync", "both"))
        self.assertEqual(calls, ["d", "15m", "d", "15m"])
        self.assertEqual(self.tails(), ("2025-09-03", "2025-09-03 15:00:00"))

    def test_missing_one_minute_slot_rejects_all_new_dates_even_with_1500_bar(self):
        def fetch(code, period, start, end, cancel):
            result = self.complete_fetch(code, period, start, end, cancel)
            if period == "15m":
                result["data"] = [row for row in result["data"] if row["time"] != "2025-09-02 10:15:00"]
            return result

        service = self.service(fetch)
        result = self.finish(service, self.start(service))
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["succeeded"], 0)
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))
        self.assertEqual(self.update_bytes(), {"d": None, "15m": None})

    def test_short_recent_window_cannot_jump_over_missing_trading_date(self):
        def fetch(code, period, start, end, cancel):
            if period == "15m":
                return document(code, period, minute_rows("2025-09-03"),
                                available_start="2025-09-03 09:45:00")
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        result = self.finish(service, self.start(service))
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(self.update_bytes(), {"d": None, "15m": None})
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))

    def test_empty_daily_with_new_minutes_and_empty_minutes_with_new_daily_fail(self):
        for empty_period in ("d", "15m"):
            with self.subTest(empty_period=empty_period):
                def fetch(code, period, start, end, cancel):
                    return document(code, period, []) if period == empty_period else self.complete_fetch(code, period, start, end, cancel)

                service = self.service(fetch)
                result = self.finish(service, self.start(service))
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["succeeded"], 0)
                self.assertEqual(self.update_bytes(), {"d": None, "15m": None})
                self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))
                service.close()

    def test_one_provider_late_tail_commits_only_common_prefix_and_remains_retryable(self):
        for lagging in ("d", "15m"):
            with self.subTest(lagging=lagging):
                code = "000002" if lagging == "d" else "000003"
                self.seed(code)
                delayed = {"active": True}

                def fetch(code, period, start, end, cancel):
                    result = self.complete_fetch(code, period, start, end, cancel)
                    if delayed["active"] and period == lagging:
                        result["data"] = [row for row in result["data"] if row["day"] < 20250903]
                        if period == "15m":
                            result["coverage"]["available_end"] = "2025-09-02 15:00:00"
                    return result

                service = self.service(fetch)
                first = self.finish(service, self.start(service, codes=[code]))
                self.assertEqual(first["status"], "failed", first)
                self.assertEqual(first["failed"], 1)
                result = first["results"][0]
                self.assertTrue(result["committed"], result)
                self.assertTrue(result["partial_sync"], result)
                self.assertEqual(result["synced_through"], "2025-09-02")
                self.assertEqual(self.tails(code), ("2025-09-02", "2025-09-02 15:00:00"))
                self.assertFalse((self.settings.kline_update_dir / "sync_state" / (code + ".json")).exists())
                delayed["active"] = False
                retried = self.finish(service, service.retry(first["id"]))
                self.assertEqual(retried["status"], "completed", retried)
                self.assertEqual(self.tails(code), ("2025-09-03", "2025-09-03 15:00:00"))
                self.assertEqual(service.positions.snapshot(code)["synced_through"], "2025-09-03")
                service.close()

    def test_already_aligned_empty_response_records_verification_without_inventing_rows(self):
        service = self.service(lambda code, period, start, end, cancel: document(code, period, []))
        before = self.tails()
        result = self.finish(service, self.start(service, target="2025-09-01"))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["empty"], 1)
        self.assertEqual(self.tails(), before)
        snapshot = service.positions.snapshot("000001")
        self.assertEqual(snapshot["synced_through"], "2025-09-01")
        restored = self.service(self.complete_fetch).positions.snapshot("000001")
        self.assertEqual(restored["synced_through"], "2025-09-01")

    def test_partial_latest_day_is_repaired_even_when_both_max_dates_match(self):
        self.seed("000001", daily_dates=("2025-08-29", "2025-09-01", "2025-09-02"),
                  minute_dates=("2025-08-29", "2025-09-01"), partial="2025-09-02")
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append((period, start, end))
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        old = service.positions.snapshot("000001")
        self.assertEqual(old["daily_latest"], "2025-09-02")
        self.assertEqual(old["minute_latest"], "2025-09-02 10:30:00")
        self.assertEqual(old["minute_complete_date"], "2025-09-01")
        result = self.finish(service, self.start(service, target="2025-09-02"))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(calls, [("15m", "2025-09-02", "2025-09-02")])
        self.assertEqual(self.tails(), ("2025-09-02", "2025-09-02 15:00:00"))
        self.assertEqual(service.positions.snapshot("000001")["synced_through"], "2025-09-02")

    def test_cancellation_after_daily_download_keeps_both_periods_at_old_cutoff(self):
        entered = threading.Event()

        def fetch(code, period, start, end, cancel):
            if period == "15m":
                entered.set()
                cancel.wait(5)
                raise UpdateCancelled()
            return self.complete_fetch(code, period, start, end, cancel)

        service = self.service(fetch)
        job = self.start(service)
        self.assertTrue(entered.wait(2))
        service.cancel(job["id"])
        result = self.finish(service, job)
        self.assertEqual(result["status"], "cancelled", result)
        self.assertEqual(result["processed"], 0)
        self.assertEqual(self.update_bytes(), {"d": None, "15m": None})
        self.assertEqual(self.tails(), ("2025-09-01", "2025-09-01 15:00:00"))

    def test_restarted_sync_job_resumes_unfinished_stock_as_both_periods(self):
        service = self.service(self.complete_fetch)
        first = self.finish(service, self.start(service))
        service.close()
        path = self.settings.kline_update_dir / "jobs" / (first["id"] + ".json")
        pending = json.loads(path.read_text(encoding="utf-8"))
        pending.update(status="running", processed=0, succeeded=0, failed=0, empty=0,
                       results=[], current_code="000001", finished_at=None)
        atomic_json(path, pending)
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append(period)
            return self.complete_fetch(code, period, start, end, cancel)

        restarted = self.service(fetch)
        self.assertEqual(restarted.get(first["id"])["status"], "interrupted")
        result = self.finish(restarted, restarted.retry(first["id"]))
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["mode"], "sync")
        # A completed verified stock may reuse its persisted same-target check;
        # it must never be treated as a single-period manual request on retry.
        self.assertIn(calls, ([], ["d", "15m"]))

    def test_sync_target_uses_shanghai_1530_not_browser_local_timezone(self):
        from app.kline_update import sync_target_date
        china = timezone(timedelta(hours=8))
        before = datetime(2025, 9, 3, 15, 29, 59, tzinfo=china)
        boundary = datetime(2025, 9, 3, 15, 30, tzinfo=china)
        self.assertEqual(sync_target_date(before).isoformat(), "2025-09-02")
        self.assertEqual(sync_target_date(boundary).isoformat(), "2025-09-03")
        self.assertEqual(sync_target_date(boundary.astimezone(timezone.utc)).isoformat(), "2025-09-03")
        self.assertEqual(sync_target_date(datetime(2025, 9, 8, 9, 0, tzinfo=china)).isoformat(), "2025-09-05")
        self.assertEqual(sync_target_date(datetime(2025, 9, 7, 17, 0, tzinfo=china)).isoformat(), "2025-09-05")


class SyncApiTests(SyncFixtures):
    def test_default_one_click_sync_accepts_only_scope_and_codes(self):
        application = create_app(self.settings, self.repo)
        service = application.state.update_service
        service.fetcher = self.complete_fetch
        with patch.object(service, "check", return_value=copy.deepcopy(READY)), \
                patch("app.kline_update.sync_target_date", return_value=datetime(2025, 9, 3).date()), \
                TestClient(application) as client:
            response = client.post("/api/kline-update/sync", json={})
            self.assertEqual(response.status_code, 202, response.text)
            result = self.finish(service, response.json())
            self.assertEqual((result["mode"], result["period"], result["total"]), ("sync", "both", 1))
            self.assertEqual(result["status"], "completed", result)
            for body in ({"period": "d"}, {"start": "2025-09-01"}, {"end": "2025-09-02"},
                         {"target_date": "2025-09-01"}, {"scope": "selected", "codes": ["../bad"]},
                         {"output": str(self.root / "unexpected")}):
                with self.subTest(body=body):
                    invalid = client.post("/api/kline-update/sync", json=body)
                    self.assertIn(invalid.status_code, (400, 422), invalid.text)
            foreign = client.post("/api/kline-update/sync", json={}, headers={"Origin": "https://example.com"})
            self.assertEqual(foreign.status_code, 403)
            history = client.get("/api/kline-update/jobs").json()["jobs"]
            self.assertEqual(len(history), 1)
            self.assertEqual(self.tails(), ("2025-09-03", "2025-09-03 15:00:00"))


if __name__ == "__main__":
    unittest.main()
