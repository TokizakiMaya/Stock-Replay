"""Download jobs use fake providers and isolated files; no network or real market writes."""
import copy
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import Settings, load_settings
from app.data import Repository
from app.kline_update import (
    KlineUpdateService, UpdateCancelled, UpdateConflict, atomic_json,
    china_today, merge_download, validate_request,
)
from app.main import create_app
from app.paper import PaperConflict, PaperStore


READY = {"project_available": True, "dependencies": {
    period: {"available": True, "message": ""} for period in ("d", "15m")}}


def day_bar(day=20250901, close=10):
    return {"day": day, "open": 10, "high": max(12, close), "low": 9,
            "close": close, "volume": 123, "amount_wan": 12.3,
            "change": 0, "change_pct": "0%", "turnover_pct": "1%"}


def minute_bar(time="2025-09-01 09:45:00", close=10):
    return {"time": time, "day": int(time[:10].replace("-", "")), "open": 10,
            "high": max(12, close), "low": 9, "close": close,
            "volume": 12300, "amount": 123000}


def document(rows, code="002624", period="d"):
    return {"code": code, "name": "提供者名称", "period": period,
            "source": "sohu" if period == "d" else "sina",
            "adjust": "unknown" if period == "d" else "none",
            "volume_unit": "hand" if period == "d" else "share",
            "amount_unit": "wan_yuan" if period == "d" else "yuan", "data": rows}


class IsolatedFiles(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.history, self.minutes = self.root / "history", self.root / "minutes"
        self.history.mkdir()
        self.minutes.mkdir()
        self.settings = Settings(
            history_dirs=[self.history], history_15m_dirs=[self.minutes],
            tick_root=self.root / "ticks", cache_dir=self.root / "cache",
            paper_db=self.root / "paper.sqlite3", kline_project_dir=self.root / "provider",
            kline_python=Path(sys.executable), kline_update_dir=self.root / "updates",
            index_refresh_seconds=3600,
        )
        self.repo = Repository(self.settings)
        self.services = []

    def tearDown(self):
        for service in self.services:
            service.close()
        self.temporary.cleanup()

    def service(self, fetcher):
        service = KlineUpdateService(self.settings, self.repo, fetcher=fetcher)
        service.check = lambda: copy.deepcopy(READY)
        self.services.append(service)
        return service

    def finish(self, service, job):
        service.thread.join(timeout=6)
        self.assertFalse(service.thread.is_alive(), "Fake download did not finish")
        return service.get(job["id"])

    @staticmethod
    def start(service, **overrides):
        arguments = {"period": "d", "scope": "selected", "codes": ["002624"],
                     "start": "2025-09-01", "end": "2025-09-03"}
        arguments.update(overrides)
        return service.start(**arguments)


class MergeDownloadTests(IsolatedFiles):
    def test_daily_merge_keeps_old_dates_replaces_overlap_and_is_idempotent(self):
        path = self.root / "output" / "002624_kline.json"
        original = document([day_bar(20250829), day_bar(20250901)])
        merge_download(path, original, "002624", "d", "2025-08-01", "2025-09-03", "本地名称")
        update = document([day_bar(20250902, 11), day_bar(20250901, 12)])
        result = merge_download(path, update, "002624", "d", "2025-09-01", "2025-09-03")
        self.assertEqual(result, {"status": "updated", "rows": 2, "latest": "2025-09-02"})
        first = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([bar["day"] for bar in first["data"]], [20250902, 20250901, 20250829])
        self.assertEqual(first["data"][1]["close"], 12)
        self.assertEqual(first["name"], "本地名称")
        merge_download(path, update, "002624", "d", "2025-09-01", "2025-09-03")
        second = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(first["data"], second["data"])
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_minutes_merge_on_complete_timestamp_and_preserve_auction(self):
        path = self.root / "002624_kline.json"
        rows = [minute_bar("2025-09-01 09:25:00"), minute_bar("2025-09-01 09:45:00")]
        merge_download(path, document(rows, period="15m"), "002624", "15m", "2025-09-01", "2025-09-01")
        rows = [minute_bar("2025-09-01 09:45:00", 11), minute_bar("2025-09-01 10:00:00", 12)]
        merge_download(path, document(rows, period="15m"), "002624", "15m", "2025-09-01", "2025-09-01")
        result = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([bar["time"] for bar in result["data"]], [
            "2025-09-01 10:00:00", "2025-09-01 09:45:00", "2025-09-01 09:25:00"])
        self.assertEqual(result["data"][1]["close"], 11)

    def test_empty_or_invalid_response_never_replaces_existing_data(self):
        path = self.root / "002624_kline.json"
        good = document([day_bar()])
        merge_download(path, good, "002624", "d", "2025-09-01", "2025-09-03")
        before = path.read_bytes()
        empty = merge_download(path, document([]), "002624", "d", "2025-09-01", "2025-09-03")
        self.assertEqual(empty["status"], "empty")
        self.assertEqual(path.read_bytes(), before)
        invalid = []
        for field, value in (("code", "000001"), ("period", "15m"), ("volume_unit", "share"),
                             ("amount_unit", "yuan"), ("adjust", "qfq"), ("source", "other"), ("data", {})):
            value_document = copy.deepcopy(good)
            value_document[field] = value
            invalid.append(value_document)
        for row in (day_bar(20250904), day_bar(20250230), {**day_bar(), "volume": -1},
                    {**day_bar(), "close": float("nan")}, {**day_bar(), "amount_wan": -1},
                    {**day_bar(), "high": 5}, {**day_bar(), "open": True}):
            invalid.append(document([row]))
        invalid.append(document([day_bar(), day_bar(close=11)]))
        for bad in invalid:
            with self.subTest(bad=bad):
                with self.assertRaises((ValueError, TypeError)):
                    merge_download(path, bad, "002624", "d", "2025-09-01", "2025-09-03")
                self.assertEqual(path.read_bytes(), before)

    def test_minute_time_validation_and_corrupt_existing_file_are_non_destructive(self):
        path = self.root / "002624_kline.json"
        for row in (minute_bar("2025-09-01 09:46:00"), minute_bar("2025-09-01 09:45:01"),
                    {**minute_bar(), "day": 20250902}):
            with self.assertRaises(ValueError):
                merge_download(path, document([row], period="15m"), "002624", "15m", "2025-09-01", "2025-09-01")
            self.assertFalse(path.exists())
        path.write_text("not-json", encoding="utf-8")
        with self.assertRaises(ValueError):
            merge_download(path, document([minute_bar()], period="15m"), "002624", "15m", "2025-09-01", "2025-09-01")
        self.assertEqual(path.read_text(encoding="utf-8"), "not-json")


class DownloadJobTests(IsolatedFiles):
    def test_success_refreshes_catalog_and_chart_without_changing_source_files(self):
        source = self.history / "002624_kline.json"
        atomic_json(source, {**document([day_bar(20250829)]), "name": "本地股票"})
        before = source.read_bytes()
        self.assertEqual(len(self.repo.catalog()), 1)
        self.assertEqual(len(self.repo.daily("002624")["rows"]), 1)
        service = self.service(lambda code, period, start, end, cancel: document([day_bar()], code))
        job = self.finish(service, self.start(service, codes=["002624", "000001", "002624"]))
        self.assertEqual((job["status"], job["total"], job["processed"], job["succeeded"]), ("completed", 2, 2, 2))
        self.assertEqual([item["code"] for item in self.repo.catalog()], ["000001", "002624"])
        self.assertEqual([row["date"] for row in self.repo.daily("002624")["rows"]], ["2025-08-29", "2025-09-01"])
        self.assertEqual(self.repo.daily("002624")["name"], "本地股票")
        self.assertEqual(source.read_bytes(), before)
        restarted = self.service(lambda *args: self.fail("History must not re-fetch"))
        restored = restarted.get(job["id"])
        self.assertEqual(restored["status"], "completed")
        self.assertEqual(restored["results"], job["results"])
        self.assertNotIn("codes", restored)

    def test_partial_failures_retry_only_failed_codes_and_keep_empty_distinct(self):
        calls = []
        failing = {"000002"}

        def fetch(code, period, start, end, cancel):
            calls.append(code)
            if code in failing:
                raise OSError("模拟接口离线")
            return document([] if code == "000003" else [day_bar()], code)

        service = self.service(fetch)
        first = self.finish(service, self.start(service, codes=["000001", "000002", "000003"]))
        self.assertEqual((first["status"], first["succeeded"], first["failed"], first["empty"]), ("partial", 1, 1, 1))
        self.assertIn("模拟接口离线", first["results"][1]["error"])
        failing.clear()
        second = self.finish(service, service.retry(first["id"]))
        self.assertEqual(second["status"], "completed")
        self.assertEqual(calls, ["000001", "000002", "000003", "000002"])
        self.assertEqual(second["total"], 1)
        with self.assertRaisesRegex(ValueError, "没有失败"):
            service.retry(second["id"])

    def test_running_job_rejects_concurrent_launch_and_cancel_prevents_commit(self):
        entered = threading.Event()

        def fetch(code, period, start, end, cancel):
            entered.set()
            if not cancel.wait(5):
                raise AssertionError("Cancellation was not delivered")
            # Even a provider that returns late cannot commit after cancellation.
            return document([day_bar()], code)

        service = self.service(fetch)
        job = self.start(service, codes=["000001", "000002"])
        self.assertTrue(entered.wait(2))
        with self.assertRaises(UpdateConflict):
            self.start(service)
        other = self.service(fetch)
        with self.assertRaises(UpdateConflict):
            self.start(other)
        self.assertEqual(service.cancel(job["id"])["status"], "cancelling")
        final = self.finish(service, job)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["processed"], 0)
        self.assertEqual(list(self.settings.kline_update_dir.glob("d/*_kline.json")), [])
        service.fetcher = lambda code, period, start, end, cancel: document([day_bar()], code)
        retried = self.finish(service, service.retry(job["id"]))
        self.assertEqual((retried["total"], retried["succeeded"]), (2, 2))

    def test_restart_marks_unfinished_job_interrupted_and_retries_remaining_codes(self):
        job_id = "c" * 32
        stored = {"id": job_id, "status": "running", "period": "d", "scope": "selected",
                  "codes": ["000001", "000002"], "names": {}, "start": "2025-09-01", "end": "2025-09-03",
                  "total": 2, "processed": 1, "succeeded": 1, "failed": 0, "empty": 0,
                  "current_code": "000002", "created_at": "2025-09-04T10:00:00+08:00",
                  "finished_at": None, "message": "正在拉取", "logs": [],
                  "results": [{"code": "000001", "status": "updated", "rows": 1, "latest": "2025-09-01"}]}
        atomic_json(self.settings.kline_update_dir / "jobs" / (job_id + ".json"), stored)
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append(code)
            return document([day_bar()], code)

        service = self.service(fetch)
        restored = service.get(job_id)
        self.assertEqual(restored["status"], "interrupted")
        self.assertIsNone(restored["current_code"])
        retried = self.finish(service, service.retry(job_id))
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(calls, ["000002"])

    def test_long_range_chunks_and_failed_later_chunk_leave_stock_unwritten(self):
        calls = []

        def fetch(code, period, start, end, cancel):
            calls.append((start, end))
            if len(calls) == 2:
                raise ValueError("第二段下载失败")
            return document([day_bar(int(start.replace("-", "")))], code)

        service = self.service(fetch)
        result = self.finish(service, self.start(service, start="2024-01-01", end="2025-09-01"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(calls, [("2024-01-01", "2024-12-30"), ("2024-12-31", "2025-09-01")])
        self.assertFalse((self.settings.kline_update_dir / "d" / "002624_kline.json").exists())

    def test_jobs_created_in_same_second_stay_newest_first_after_reload(self):
        service = self.service(lambda code, period, start, end, cancel: document([day_bar()], code))
        with patch("app.kline_update.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2025, 9, 4, 10, 0, 0, 100000, tzinfo=timezone(timedelta(hours=8)))
            first = self.finish(service, self.start(service))
            clock.now.return_value = datetime(2025, 9, 4, 10, 0, 0, 200000, tzinfo=timezone(timedelta(hours=8)))
            second = self.finish(service, self.start(service))
        self.assertEqual([job["id"] for job in service.list_jobs()], [second["id"], first["id"]])
        restored = self.service(service.fetcher)
        self.assertEqual([job["id"] for job in restored.list_jobs()], [second["id"], first["id"]])

    def test_minute_rolling_window_is_fetched_once_and_reports_coverage(self):
        calls = []
        coverage = {"mode": "latest_window", "requested_bars": 8000, "returned_bars": 1,
                    "available_start": "2025-09-01 09:45:00", "available_end": "2025-09-01 09:45:00",
                    "message": "仅返回最近窗口"}

        def fetch(code, period, start, end, cancel):
            calls.append((period, start, end))
            return dict(document([minute_bar()], code, period), coverage=coverage)

        service = self.service(fetch)
        final = self.finish(service, self.start(service, period="15m", start="2023-01-01"))
        self.assertEqual(final["status"], "completed")
        self.assertEqual(calls, [("15m", "2023-01-01", "2025-09-03")])
        self.assertEqual(final["results"][0]["coverage"], coverage)

    def test_intraday_updates_are_readable_and_existing_paper_account_detects_change(self):
        source = self.minutes / "002624_kline.json"
        atomic_json(source, document([minute_bar(), minute_bar("2025-09-01 10:00:00", 11)], period="15m"))
        atomic_json(self.history / "002624_kline.json", document([day_bar(20250829)]))
        before = source.read_bytes()
        store = PaperStore(self.repo, self.settings.paper_db)
        account = store.create("002624", start_time="2025-09-01 09:45:00")
        self.assertEqual(len(store._signature("002624")), 2)
        self.assertFalse(account["source_changed"])
        self.assertEqual(self.repo.intraday("002624")["rows"][0]["close"], 10)
        service = self.service(lambda code, period, start, end, cancel: document([minute_bar(close=12)], code, period))
        final = self.finish(service, self.start(service, period="15m"))
        self.assertEqual(final["status"], "completed")
        self.assertEqual(self.repo.intraday("002624")["rows"][0]["close"], 12)
        self.assertEqual(self.repo.intraday("002624")["rows"][0]["volume"], 123)
        self.assertTrue(store.get(account["id"])["source_changed"])
        with self.assertRaises(PaperConflict):
            store.control(account["id"], "step", account["version"], "update_request_1")
        self.assertEqual(source.read_bytes(), before)

    def test_request_validation_and_unavailable_provider_do_not_create_jobs(self):
        tomorrow = (china_today() + timedelta(days=1)).isoformat()
        cases = [
            ("d", "selected", ["../bad"], "2025-09-01", "2025-09-03"),
            ("d", "selected", [], "2025-09-01", "2025-09-03"),
            ("d", "all", ["000001"], "2025-09-01", "2025-09-03"),
            ("d", "selected", ["000001"], "2025-02-30", "2025-09-03"),
            ("d", "selected", ["000001"], "2025-09-03", "2025-09-01"),
            ("d", "selected", ["000001"], "2025-09-01", tomorrow),
            ("d", "selected", ["000001"], "2000-01-01", "2025-09-01"),
        ]
        for values in cases:
            with self.subTest(values=values), self.assertRaises(ValueError):
                validate_request(*values)
        service = self.service(lambda *args: self.fail("Unavailable provider must not run"))
        service.check = lambda: {"project_available": False, "dependencies": {
            period: {"available": False, "message": "请配置 API 项目"} for period in ("d", "15m")}}
        with self.assertRaisesRegex(ValueError, "请配置"):
            self.start(service)
        self.assertFalse(self.settings.kline_update_dir.exists())

    def test_settings_resolve_update_paths_and_reject_overlap_with_original_data(self):
        config = self.root / "config.json"
        atomic_json(config, {"history_dirs": ["history"], "history_15m_dirs": [], "tick_root": "ticks",
                             "kline_update_dir": "downloaded", "kline_project_dir": "provider",
                             "kline_python": str(sys.executable)})
        settings = load_settings(config)
        self.assertEqual(settings.kline_update_dir, self.root / "downloaded")
        self.assertEqual(settings.kline_project_dir, self.root / "provider")
        self.assertEqual(settings.all_history_dirs[-1], self.root / "downloaded" / "d")
        for invalid in (self.history, self.history / "updates", self.root):
            with self.subTest(path=invalid), self.assertRaisesRegex(ValueError, "原行情目录"):
                Settings(history_dirs=[self.history], history_15m_dirs=[], tick_root=self.root / "ticks",
                         kline_update_dir=invalid)


class UpdateApiTests(IsolatedFiles):
    def test_http_job_lifecycle_validation_origin_and_concurrent_launch(self):
        entered = threading.Event()

        def fetch(code, period, start, end, cancel):
            entered.set()
            cancel.wait(5)
            raise UpdateCancelled()

        application = create_app(self.settings, self.repo)
        service = application.state.update_service
        service.fetcher = fetch
        body = {"period": "d", "scope": "selected", "codes": ["002624"],
                "start": "2025-09-01", "end": "2025-09-03"}
        with patch.object(service, "check", return_value=copy.deepcopy(READY)), TestClient(application) as client:
            response = client.get("/api/kline-update/config")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json()["local_stock_count"], 0)
            denied = client.post("/api/kline-update/jobs", json=body, headers={"Origin": "https://example.com"})
            self.assertEqual(denied.status_code, 403)
            for invalid in ({**body, "codes": ["../config"]}, {**body, "output": str(self.history)},
                            {**body, "period": "week"}, {**body, "start": "not-a-date"}):
                with self.subTest(payload=invalid):
                    bad = client.post("/api/kline-update/jobs", json=invalid)
                    self.assertIn(bad.status_code, (400, 422), bad.text)
            response = client.post("/api/kline-update/jobs", json=body)
            self.assertEqual(response.status_code, 202, response.text)
            job = response.json()
            self.assertTrue(entered.wait(2))
            self.assertEqual(client.post("/api/kline-update/jobs", json=body).status_code, 409)
            url = "/api/kline-update/jobs/" + job["id"]
            self.assertEqual(client.get(url).json()["id"], job["id"])
            self.assertEqual(client.get("/api/kline-update/jobs").json()["jobs"][0]["id"], job["id"])
            self.assertEqual(client.post(url + "/cancel").status_code, 200)
            final = self.finish(service, job)
            self.assertEqual(final["status"], "cancelled")
            self.assertEqual(client.get("/api/kline-update/jobs/not-found").status_code, 404)
            service.fetcher = lambda code, period, start, end, cancel: document([day_bar()], code)
            retried = client.post(url + "/retry")
            self.assertEqual(retried.status_code, 202, retried.text)
            self.assertEqual(self.finish(service, retried.json())["succeeded"], 1)
            daily = client.get("/api/stocks/002624/daily")
            self.assertEqual(daily.status_code, 200, daily.text)
            self.assertEqual(daily.json()["rows"][0]["date"], "2025-09-01")
            page = client.get("/update")
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn("更新 K 线", page.text)


if __name__ == "__main__":
    unittest.main()
