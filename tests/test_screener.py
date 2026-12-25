"""Independent MACD arithmetic and bounded, timestamp-frozen job behavior."""
import copy
import threading
import time
import unittest
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from app.indicators import macd
from app.screener import MacdScreenService, daily_signal_points


def daily_rows(prices):
    first = datetime(2025, 1, 1)
    return [{"date": (first + timedelta(days=index)).strftime("%Y-%m-%d"),
             "close": value, "volume": 1000} for index, value in enumerate(prices)]


def context_for(rows):
    cutoff = rows[-1]["date"]
    next_day = (datetime.strptime(cutoff, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return {"account_id": "account_test_01", "as_of": next_day + " 10:00:00", "daily_as_of": cutoff}


class RepositoryFixture:
    def __init__(self, data=None, count=1):
        rows = daily_rows([10] * 34 + [11]) if data is None else data
        self.rows = {"%06d" % (index + 1): copy.deepcopy(rows) for index in range(count)}
        self.catalog_error = None
        self.stock_errors = {}
        self.warnings = {}
        self.reads = []
        self.catalog_entered = threading.Event()
        self.catalog_release = None
        self.read_entered = threading.Event()
        self.read_release = None
        self.block_code = None

    def catalog(self):
        self.catalog_entered.set()
        if self.catalog_release is not None:
            if not self.catalog_release.wait(3):
                raise RuntimeError("test catalog release timed out")
        if self.catalog_error:
            raise self.catalog_error
        return [{"code": code, "name": "Stock " + code} for code in self.rows]

    def _read(self, code, period):
        self.reads.append((code, period))
        if code == self.block_code:
            self.read_entered.set()
            if not self.read_release.wait(3):
                raise RuntimeError("test stock release timed out")
        if code in self.stock_errors:
            raise self.stock_errors[code]
        return {"rows": copy.deepcopy(self.rows[code]), "warnings": self.warnings.get(code, [])}

    def daily(self, code):
        return self._read(code, "d")

    def intraday(self, code):
        raise AssertionError("15-minute data must never enter daily MACD screening")


class MacdArithmeticTests(unittest.TestCase):
    def test_seed_lengths_and_first_real_cross_have_known_step_response(self):
        result = macd([10] * 34 + [11])
        self.assertEqual(result["dif"][:25], [None] * 25)
        self.assertEqual(result["dea"][:33], [None] * 33)
        self.assertEqual(result["hist"][:33], [None] * 33)
        self.assertEqual(result["dif"][33], 0)
        self.assertEqual(result["dea"][33], 0)
        # One unit step after a constant warm-up has this exact EMA response.
        expected_dif = 2 / 13 - 2 / 27
        self.assertAlmostEqual(result["dif"][-1], expected_dif, places=13)
        self.assertAlmostEqual(result["dea"][-1], expected_dif / 5, places=13)
        self.assertAlmostEqual(result["hist"][-1], expected_dif * 8 / 5, places=13)

    def test_nonlinear_series_matches_independent_decimal_recurrence(self):
        prices = [10 + (index % 7) / 5 + index / 100 for index in range(80)]
        with localcontext() as precision:
            precision.prec = 40
            data = [Decimal(str(value)) for value in prices]
            fast = sum(data[:12]) / 12
            slow = sum(data[:26]) / 26
            for index in range(12, 26):
                fast += (data[index] - fast) * Decimal(2) / 13
            dif = [fast - slow]
            for value in data[26:]:
                fast += (value - fast) * Decimal(2) / 13
                slow += (value - slow) * Decimal(2) / 27
                dif.append(fast - slow)
            dea = sum(dif[:9]) / 9
            for value in dif[9:]:
                dea += (value - dea) / 5
        result = macd(prices)
        self.assertAlmostEqual(result["dif"][-1], float(dif[-1]), places=12)
        self.assertAlmostEqual(result["dea"][-1], float(dea), places=12)
        self.assertAlmostEqual(result["hist"][-1], float(2 * (dif[-1] - dea)), places=12)
        prefix = macd(prices[:44])
        for key in prefix:
            self.assertEqual(prefix[key], result[key][:44])

    def test_custom_parameters_missing_values_and_invalid_parameters(self):
        result = macd([1, 2, 3, 4, 5], fast=2, slow=3, signal=2)
        self.assertEqual(result["dif"], [None, None, .5, .5, .5])
        self.assertEqual(result["dea"], [None, None, None, .5, .5])
        self.assertEqual(result["hist"], [None, None, None, 0, 0])
        self.assertIsNone(macd([10] * 35 + [float("nan")])["dif"][-1])
        for kwargs in ({"fast": True}, {"slow": 0}, {"signal": 1.5}, {"fast": 26}, {"fast": 30}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                macd([10] * 40, **kwargs)


class ScreenServiceTests(unittest.TestCase):
    def setUp(self):
        self.services = []
        self.release_events = []

    def tearDown(self):
        for event in self.release_events:
            event.set()
        for service in self.services:
            service.close()

    def service(self, repo):
        service = MacdScreenService(repo)
        self.services.append(service)
        return service

    def wait(self, service, job_id):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            snapshot = service.get(job_id)
            if snapshot["status"] in ("completed", "failed", "cancelled"):
                return snapshot
            threading.Event().wait(.005)
        self.fail("screening worker did not finish")

    def screen(self, rows, period="d", lookback=1, context=None, count=1):
        repo = RepositoryFixture(rows, count=count)
        service = self.service(repo)
        context = context_for(rows) if context is None else context
        job = service.start(context, period=period, lookback=lookback)
        return self.wait(service, job["id"]), repo

    def test_daily_signal_uses_only_its_completed_candle_values(self):
        rows = daily_rows([10] * 34 + [11])
        cutoff = context_for(rows)
        before, _ = self.screen(rows, context=cutoff)
        future = daily_rows([10] * 34 + [11, 999999, .01, 9999999])
        after, _ = self.screen(future, context=cutoff)
        self.assertEqual(before["results"], after["results"])
        self.assertEqual(before["status"], "completed")
        self.assertEqual((before["scanned"], before["matched"], before["skipped"]), (1, 1, 0))
        result = before["results"][0]
        self.assertEqual(result["signal_time"], cutoff["daily_as_of"] + " 15:00:00")
        self.assertEqual(result["date"], cutoff["daily_as_of"])
        self.assertEqual(result["signal_id"], "000001_d_20250204")
        self.assertEqual(result["period"], "d")
        self.assertNotIn("latest_time", result)
        self.assertNotIn("bars_ago", result)
        self.assertEqual(before["matched_stocks"], 1)
        self.assertEqual(result["close"], 11)
        self.assertAlmostEqual(result["dif"], 2 / 13 - 2 / 27)

    def test_compatibility_recent_date_window_retains_signal_after_death_cross(self):
        rows = daily_rows([10] * 34 + [11, 11, 11])
        excluded, _ = self.screen(rows, lookback=2)
        included, _ = self.screen(rows, lookback=3)
        self.assertEqual(excluded["matched"], 0)
        self.assertEqual(included["results"][0]["date"], rows[-3]["date"])
        fallen, _ = self.screen(daily_rows([10] * 34 + [11, .1]), lookback=2)
        self.assertEqual(fallen["matched"], 1)
        self.assertEqual(fallen["results"], included["results"])
        self.assertEqual(fallen["skipped"], 0)

    def test_invalid_history_and_insufficient_warmup_cannot_generate_signal(self):
        baseline = daily_rows([10] * 34 + [11])
        fixed = context_for(baseline)
        cases = [baseline[:-1], daily_rows([10] * 33 + [11])]
        for field, value in (("close", 0), ("close", float("inf")), ("close", None)):
            rows = copy.deepcopy(baseline)
            rows[-1][field] = value
            cases.append(rows)
        for index, rows in enumerate(cases):
            with self.subTest(index=index):
                context = context_for(rows) if index == 1 else fixed
                result, _ = self.screen(rows, context=context)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["skipped"], 1)
                self.assertEqual(result["matched"], 0)
                self.assertTrue(result["warnings"])

    def test_two_signals_for_one_stock_are_distinct_and_stably_ordered(self):
        prices = [10] * 80
        prices[62], prices[63:75], prices[75], prices[76:] = 40, [1] * 12, 100, [1] * 4
        rows = daily_rows(prices)
        context = dict(context_for(rows), window_start=rows[60]["date"])
        result, repo = self.screen(rows, context=context, lookback=20, count=2)
        self.assertEqual(result["matched"], 4)
        self.assertEqual(result["matched_stocks"], 2)
        self.assertEqual([(r["date"], r["code"]) for r in result["results"]],
                         [(rows[62]["date"], "000001"), (rows[62]["date"], "000002"),
                          (rows[75]["date"], "000001"), (rows[75]["date"], "000002")])
        self.assertEqual(len({r["signal_id"] for r in result["results"]}), 4)
        self.assertTrue(all(period == "d" for _, period in repo.reads))
        self.assertEqual([r["close"] for r in result["results"]], [40, 40, 100, 100])

    def test_window_is_fixed_and_missing_later_bars_do_not_remove_old_signal(self):
        rows = daily_rows([10] * 34 + [11, 1, 1, 1])
        context = dict(context_for(rows), window_start=rows[34]["date"])
        complete, _ = self.screen(rows, context=context, lookback=1)
        stale, _ = self.screen(rows[:35], context=context, lookback=1)
        self.assertEqual(complete["matched"], 1)
        self.assertEqual(stale["results"], complete["results"])
        self.assertEqual(stale["skipped"], 0)
        narrower, _ = self.screen(rows, context=dict(context, window_start=rows[35]["date"]), lookback=20)
        self.assertEqual(narrower["matched"], 0)

    def test_later_changed_prices_invalid_rows_and_zero_volume_preserve_event(self):
        initial = daily_rows([10] * 34 + [11])
        signal_date = initial[-1]["date"]
        expected = daily_signal_points(initial, "000001", "Stock 000001", signal_date, signal_date)
        for future in ([.1, .1], [99, 99], [None, 2], [float("nan"), 3], [0, 3]):
            rows = daily_rows([10] * 34 + [11] + future)
            rows[-1]["volume"] = 0
            context = dict(context_for(rows), window_start=signal_date)
            with self.subTest(future=future):
                job, _ = self.screen(rows, context=context, lookback=20)
                self.assertEqual(job["results"], expected)
                self.assertEqual(job["skipped"], 0)
        duplicated = daily_rows([10] * 34 + [11, .1])
        duplicated.append(copy.deepcopy(duplicated[-1]))
        self.assertEqual(daily_signal_points(duplicated, "000001", "Stock 000001", signal_date, duplicated[-1]["date"]), expected)

    def test_pure_function_and_job_same_event_and_signal_volume_required(self):
        rows = daily_rows([10] * 34 + [11])
        context = dict(context_for(rows), window_start=rows[-1]["date"])
        before = copy.deepcopy(rows)
        expected = daily_signal_points(rows, "000001", "Stock 000001", context["window_start"], context["daily_as_of"])
        job, _ = self.screen(rows, context=context)
        self.assertEqual(job["results"], expected)
        self.assertEqual(rows, before)
        self.assertEqual(expected[0]["hist"], 2 * (expected[0]["dif"] - expected[0]["dea"]))
        for volume in (0, None, -1):
            with self.subTest(volume=volume):
                rows[-1]["volume"] = volume
                result, _ = self.screen(rows, context=context)
                self.assertEqual(result["matched"], 0)
                self.assertTrue(result["warnings"])

    def test_15_minute_period_is_rejected_without_reading_it(self):
        repo = RepositoryFixture()
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        with self.assertRaisesRegex(ValueError, "仅按日 K"):
            service.start(context, period="15m")
        self.assertEqual(repo.reads, [])

    def test_entire_catalog_scans_over_search_limit_with_per_stock_errors(self):
        repo = RepositoryFixture(count=251)
        repo.stock_errors["000002"] = FileNotFoundError("missing")
        repo.stock_errors["000003"] = ValueError("bad data")
        repo.warnings["000001"] = ["private long source path", "future diagnostics"]
        service = self.service(repo)
        job = self.wait(service, service.start(context_for(repo.rows["000001"]))["id"])
        self.assertEqual(job["total"], 251)
        self.assertEqual(job["scanned"], 251)
        self.assertEqual(job["matched"], 249)
        self.assertEqual(job["skipped"], 2)
        self.assertIn("000251", {row["code"] for row in job["results"]})
        self.assertEqual(len(repo.reads), 251)
        self.assertIn("2 条数据提示", " ".join(job["warnings"]))
        self.assertNotIn("private", " ".join(job["warnings"]))

    def test_start_does_not_block_on_catalog_and_context_and_get_are_copies(self):
        repo = RepositoryFixture()
        repo.catalog_release = threading.Event()
        self.release_events.append(repo.catalog_release)
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        first = service.start(context)
        self.assertEqual(first["status"], "queued")
        self.assertTrue(repo.catalog_entered.wait(1))
        context["as_of"] = "2099-01-01 15:00:00"
        first["results"].append({"code": "injected"})
        first["daily_as_of"] = "2099-01-01"
        repo.catalog_release.set()
        complete = self.wait(service, first["id"])
        self.assertEqual(complete["as_of"], "2025-02-05 10:00:00")
        self.assertEqual(complete["results"][0]["code"], "000001")
        complete["results"][0]["code"] = "changed"
        self.assertEqual(service.get(first["id"])["results"][0]["code"], "000001")

    def test_cancel_freezes_partial_results_and_refuses_overlap_until_read_finishes(self):
        repo = RepositoryFixture(count=3)
        repo.block_code, repo.read_release = "000002", threading.Event()
        self.release_events.append(repo.read_release)
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        job = service.start(context)
        self.assertTrue(repo.read_entered.wait(1))
        with self.assertRaisesRegex(ValueError, "正在运行"):
            service.start(context)
        cancelled = service.cancel(job["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["scanned"], 1)
        self.assertEqual(cancelled["matched"], 1)
        with self.assertRaisesRegex(ValueError, "正在运行"):
            service.start(context)
        repo.read_release.set()
        deadline = time.monotonic() + 2
        replacement = None
        while replacement is None and time.monotonic() < deadline:
            try:
                replacement = service.start(context)
            except ValueError:
                threading.Event().wait(.005)
        self.assertIsNotNone(replacement)
        self.assertEqual(service.get(job["id"]), cancelled)
        self.assertEqual(self.wait(service, replacement["id"])["status"], "completed")

    def test_cancel_during_catalog_and_close_prevent_late_updates(self):
        repo = RepositoryFixture()
        repo.catalog_release = threading.Event()
        self.release_events.append(repo.catalog_release)
        service = self.service(repo)
        job = service.start(context_for(repo.rows["000001"]))
        self.assertTrue(repo.catalog_entered.wait(1))
        cancelled = service.cancel(job["id"])
        service.close()
        repo.catalog_release.set()
        self.assertEqual(service.get(job["id"]), cancelled)
        with self.assertRaisesRegex(ValueError, "关闭"):
            service.start(context_for(repo.rows["000001"]))
        self.assertEqual(repo.reads, [])

    def test_catalog_error_fails_job_and_service_can_retry(self):
        repo = RepositoryFixture()
        repo.catalog_error = RuntimeError("catalog failure")
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        failed = self.wait(service, service.start(context)["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("股票目录", failed["error"])
        repo.catalog_error = None
        self.assertEqual(self.wait(service, service.start(context)["id"])["status"], "completed")

    def test_history_is_bounded_and_terminal_cancel_is_idempotent(self):
        repo = RepositoryFixture()
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        ids = []
        for _ in range(9):
            job = self.wait(service, service.start(context)["id"])
            ids.append(job["id"])
        with self.assertRaises(FileNotFoundError):
            service.get(ids[0])
        self.assertEqual(service.get(ids[1])["status"], "completed")
        self.assertEqual(service.cancel(ids[-1]), job)
        with self.assertRaises(FileNotFoundError):
            service.cancel("does_not_exist")

    def test_job_listing_is_newest_first_filtered_and_independently_copied(self):
        repo = RepositoryFixture()
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        first = self.wait(service, service.start(context)["id"])
        second = self.wait(service, service.start(dict(context, account_id="another_account"))["id"])
        listed = service.list_jobs()
        self.assertEqual([job["id"] for job in listed], [second["id"], first["id"]])
        self.assertEqual([job["id"] for job in service.list_jobs(context["account_id"])], [first["id"]])
        self.assertEqual(service.list_jobs("absent_account"), [])
        listed[0]["results"][0]["code"] = "changed"
        self.assertEqual(service.get(second["id"])["results"][0]["code"], "000001")

    def test_parameter_validation_and_warning_storage_bound(self):
        repo = RepositoryFixture(count=12)
        service = self.service(repo)
        context = context_for(repo.rows["000001"])
        for lookback in (0, 21, True, 1.0, "1"):
            with self.subTest(lookback=lookback), self.assertRaises(ValueError):
                service.start(context, lookback=lookback)
        for changes in ({"as_of": "bad"}, {"daily_as_of": context["as_of"][:10]}, {"daily_as_of": None}, {"account_id": ""},
                        {"window_start": "bad"}, {"window_start": context["as_of"][:10]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                service.start(dict(context, **changes))
        with self.assertRaises(ValueError):
            service.start(context, period="5m")
        with self.assertRaisesRegex(ValueError, "仅按日 K"):
            service.start(dict(context, as_of="2025-02-05 09:30:00"), period="15m")
        for code in repo.rows:
            repo.rows[code][-1]["close"] = None
        job = self.wait(service, service.start(context)["id"])
        self.assertEqual(job["skipped"], 12)
        self.assertEqual(job["warning_count"], 12)
        self.assertEqual(len(job["warnings"]), 8)


if __name__ == "__main__":
    unittest.main()
