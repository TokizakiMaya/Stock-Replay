"""Position indexing reads isolated fixtures, never the real market library."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import kline_positions as positions
from app.kline_positions import FULL_DAY_MASK, STANDARD_TIMES, PositionIndex, PositionIndexError


def daily(day):
    return {"day": day, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 123}


def minute(day, clock):
    return dict(daily(int(day.replace("-", ""))), time=day + " " + clock)


def full_day(day):
    return [minute(day, clock) for clock in STANDARD_TIMES]


class PositionIndexTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.daily = self.root / "d" / "20990101_20991231"
        self.minute = self.root / "m" / "19900101_19901231"
        self.daily.mkdir(parents=True)
        self.minute.mkdir(parents=True)
        self.settings = SimpleNamespace(
            all_history_dirs=[self.daily, self.root / "updates" / "d"],
            all_history_15m_dirs=[self.minute, self.root / "updates" / "15m"],
            kline_update_dir=self.root / "updates",
        )
        self.index = PositionIndex(self.settings)
        self.tick = 0
        self.addCleanup(self.temporary.cleanup)

    def write(self, period, rows, code="000001", directory=None, **metadata):
        directory = directory or (self.daily if period == "d" else self.minute)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (code + "_kline.json")
        document = {"code": code, "period": period, "data": rows}
        if period == "15m":
            document.update(volume_unit="share", amount_unit="yuan")
        document.update(metadata)
        path.write_text(json.dumps(document, allow_nan=True), encoding="utf-8")
        self.tick += 1
        os.utime(path, ns=(1700000000000000000 + self.tick * 1000000,) * 2)
        return path

    def synced(self, day="2026-12-23", code="000001"):
        self.write("d", [daily(day)], code=code)
        self.write("15m", full_day(day), code=code)

    def test_lazy_construction_and_empty_summary_do_not_create_files(self):
        self.assertFalse(self.settings.kline_update_dir.exists())
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        self.assertFalse(self.settings.kline_update_dir.exists())
        self.index.close()

    def test_cutoffs_use_actual_valid_rows_not_folder_names_or_order(self):
        self.write("d", [daily(20261222), daily(20261224), daily(20261223)])
        self.write("15m", full_day("2026-12-23") + [minute("2026-12-24", "10:00:00")])
        result = self.index.snapshot("000001")
        self.assertEqual(result["daily_latest"], "2026-12-24")
        self.assertEqual(result["minute_latest"], "2026-12-24 10:00:00")
        self.assertEqual(result["minute_complete_date"], "2026-12-23")
        self.assertEqual(result["synced_through"], "2026-12-23")
        self.assertEqual(self.index.summary(["000001"])["unsynced"], 1)

    def test_complete_day_requires_all_16_slots_not_just_close_or_auction(self):
        rows = full_day("2026-12-23")
        rows.pop(5)
        rows.extend([minute("2026-12-23", "09:25:00"), minute("2026-12-23", "09:30:00")])
        rows.extend(rows[-3:])
        self.write("d", [daily(20261223)])
        self.write("15m", rows)
        result = self.index.snapshot("000001")
        self.assertEqual(result["minute_latest"], "2026-12-23 15:00:00")
        self.assertIsNone(result["minute_complete_date"])
        self.assertIsNone(result["synced_through"])

    def test_complete_coverage_can_be_split_across_source_and_update_files(self):
        rows = full_day("2026-12-23")
        self.write("d", [daily(20261223)])
        self.write("15m", rows[:8])
        self.write("15m", rows[8:], directory=self.settings.all_history_15m_dirs[-1])
        result = self.index.snapshot("000001")
        self.assertEqual(result["synced_through"], "2026-12-23")
        coverage = self.index.coverage("000001", "2026-12-20", "2026-12-25")
        self.assertEqual(coverage, {"daily_dates": ["2026-12-23"], "minute_masks": {"2026-12-23": FULL_DAY_MASK}})

    def test_synced_through_is_intersection_not_minimum_of_latest_dates(self):
        self.write("d", [daily(20261221), daily(20261224)])
        self.write("15m", full_day("2026-12-21") + full_day("2026-12-23"))
        result = self.index.snapshot("000001")
        self.assertEqual(result["synced_through"], "2026-12-21")

    def test_persistent_cache_reused_by_new_instance_without_json_reads(self):
        self.synced()
        expected = self.index.snapshot("000001")
        other = PositionIndex(self.settings)
        with patch.object(positions, "_scan_file", side_effect=AssertionError("unexpected source read")):
            self.assertEqual(other.snapshot("000001"), expected)
            self.assertEqual(other.coverage("000001", "2026-12-23", "2026-12-23")["minute_masks"]["2026-12-23"], FULL_DAY_MASK)

    def test_source_edit_invalidates_summary_and_only_rereads_changed_file(self):
        self.synced()
        self.index.snapshot("000001")
        self.write("d", [daily(20261224)])
        with patch.object(positions, "_scan_file", wraps=positions._scan_file) as scan:
            self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
            scan.assert_not_called()
            result = self.index.snapshot("000001")
            self.assertEqual(scan.call_count, 1)
        self.assertEqual(result["daily_latest"], "2026-12-24")
        self.assertIsNone(result["synced_through"])

    def test_deleted_source_is_removed_from_cutoff_and_file_cache(self):
        self.synced()
        self.index.snapshot("000001")
        deleted = self.minute / "000001_kline.json"
        deleted.unlink()
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        result = self.index.snapshot("000001")
        self.assertIsNone(result["minute_latest"])
        self.assertIsNone(result["synced_through"])
        with sqlite3.connect(self.index.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM file_positions WHERE path=?", (str(deleted),)).fetchone()[0], 0)

    def test_previously_missing_update_file_is_detected(self):
        self.synced()
        original = self.index.snapshot("000001")
        self.write("d", [daily(20261224)], directory=self.settings.all_history_dirs[-1])
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        result = self.index.snapshot("000001")
        self.assertNotEqual(original["signatures"], result["signatures"])
        self.assertEqual(result["daily_latest"], "2026-12-24")

    def test_file_size_change_invalidates_cache_even_when_mtime_is_preserved(self):
        path = self.write("d", [daily(20261223)])
        self.index.snapshot("000001")
        old_mtime = path.stat().st_mtime_ns
        self.write("d", [daily(20261223), daily(20261224)])
        os.utime(path, ns=(old_mtime, old_mtime))
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        self.assertEqual(self.index.snapshot("000001")["daily_latest"], "2026-12-24")

    def test_configuration_change_invalidates_prior_snapshot(self):
        self.synced()
        self.index.snapshot("000001")
        extra = self.root / "extra"
        self.write("d", [daily(20261224)], directory=extra)
        self.settings.all_history_dirs.append(extra)
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        self.assertEqual(self.index.snapshot("000001")["daily_latest"], "2026-12-24")

    def test_broken_source_fails_without_returning_old_cutoff_or_modifying_source(self):
        self.synced()
        self.index.snapshot("000001")
        path = self.daily / "000001_kline.json"
        path.write_bytes(b'{"data":')
        before = path.read_bytes()
        with self.assertRaises(PositionIndexError):
            self.index.snapshot("000001")
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        self.assertEqual(path.read_bytes(), before)

    def test_invalid_rows_cannot_advance_cutoff(self):
        bad_price = dict(daily(20261230), close=float("nan"))
        self.write("d", [daily(20261223), daily("2026-99-99"), bad_price, dict(daily(20261229), volume=-1)])
        self.write("15m", full_day("2026-12-23") + [
            dict(minute("2026-12-24", "15:00:00"), day=20261225),
            minute("2026-12-26", "15:01:00"),
            dict(minute("2026-12-25", "15:00:00"), open=0),
        ])
        result = self.index.snapshot("000001")
        self.assertEqual(result["daily_latest"], "2026-12-23")
        self.assertEqual(result["minute_latest"], "2026-12-23 15:00:00")
        self.assertEqual(result["synced_through"], "2026-12-23")

    def test_numeric_strings_match_repository_eligibility(self):
        row = {key: str(value) for key, value in daily(20261223).items()}
        row["volume"] = "1,234"
        self.write("d", [row])
        self.assertEqual(self.index.snapshot("000001")["daily_latest"], "2026-12-23")

    def test_numeric_fastpath_rejects_bool_nonfinite_overflow_and_invalid_prices(self):
        for field in ("open", "high", "low", "close", "volume"):
            for value in (True, False, None, float("nan"), float("inf"), float("-inf"), 10 ** 400, "NaN", "Infinity"):
                with self.subTest(field=field, value=value):
                    with self.assertRaises((ValueError, OverflowError)):
                        positions._valid_prices(dict(daily(20261223), **{field: value}))
        for value in (0, -1, "0", "1e-500"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                positions._valid_prices(dict(daily(20261223), open=value))
        positions._valid_prices(dict(daily(20261223), volume=0))
        positions._valid_prices(dict(daily(20261223), volume=" 1,234% "))
        positions._valid_prices(dict(daily(20261223), open=1e308, high=1.5e308, low=1e308, close=1e308))

    def test_fast_date_validation_keeps_legacy_spellings_and_calendar_checks(self):
        for value in (20261223, "20261223", "2026-12-23", " 20261223 ", " 2026-12-23 "):
            with self.subTest(value=value):
                self.assertEqual(positions._record_date(value), "2026-12-23")
                self.assertEqual(positions._minute_time(dict(minute("2026-12-23", "15:00:00"), day=value)), "2026-12-23 15:00:00")
        for value in (True, 20261223.0, "2026-2-3", 20260229, 20261301, "2026-99-99", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                positions._record_date(value)
        for stamp in ("2026-02-29 15:00:00", "2026-12-23 25:00:00", "2026-12-23 15:00:01", "2026-12-23 15:15", "2026-12-23T15:00:00"):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                positions._minute_time(dict(daily(20261223), time=stamp))

    def test_wrong_stock_period_and_minute_units_cannot_create_cutoff(self):
        path = self.write("15m", full_day("2026-12-23"))
        for metadata in ({"code": "600000"}, {"period": "d"}, {"volume_unit": "unknown"}, {"amount_unit": "wan_yuan"}):
            document = {"code": "000001", "period": "15m", "volume_unit": "share", "amount_unit": "yuan", "data": full_day("2026-12-23")}
            document.update(metadata)
            path.write_text(json.dumps(document), encoding="utf-8")
            with self.subTest(metadata=metadata), self.assertRaises(PositionIndexError):
                self.index.snapshot("000001")
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)

    def test_missing_period_stays_unsynced_and_all_missing_is_indexed_empty(self):
        self.write("d", [daily(20261223)])
        self.index.snapshot("000001")
        empty = self.index.snapshot("000002")
        self.assertIsNone(empty["daily_latest"])
        self.assertIsNone(empty["minute_latest"])
        summary = self.index.summary(["000001", "000002", "000003"])
        self.assertEqual((summary["indexed"], summary["total"], summary["unsynced"]), (2, 3, 3))

    def test_summary_is_read_only_skips_unindexed_stale_and_uses_actual_ranges(self):
        self.synced("2026-12-22", "000001")
        self.synced("2026-12-23", "000002")
        self.index.snapshot("000001")
        self.index.snapshot("000002")
        with patch.object(positions, "_scan_file", side_effect=AssertionError("summary must not scan")):
            result = self.index.summary(["000001", "000002", "000003", "000003"])
        self.assertEqual(result, {"indexed": 2, "total": 3, "daily_min": "2026-12-22", "daily_max": "2026-12-23",
                                 "minute_min": "2026-12-22 15:00:00", "minute_max": "2026-12-23 15:00:00",
                                 "synced_min": "2026-12-22", "synced_max": "2026-12-23", "unsynced": 1})

    def test_sqlite_save_failure_rolls_back_file_cache_and_snapshot(self):
        self.synced()
        connection = self.index._connect()
        try:
            connection.execute("CREATE TRIGGER reject_stock BEFORE INSERT ON stock_positions BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(PositionIndexError, "simulated disk failure"):
            self.index.snapshot("000001")
        with sqlite3.connect(self.index.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM file_positions").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM stock_positions").fetchone()[0], 0)
            connection.execute("DROP TRIGGER reject_stock")
        self.assertEqual(self.index.snapshot("000001")["synced_through"], "2026-12-23")

    def test_cached_summary_does_not_stat_market_files_or_acquire_index_lock(self):
        self.synced()
        self.index.snapshot("000001")
        # An external edit remains explicitly cached until the next precise
        # snapshot/scan; default summary still rejects the stale signature.
        self.write("d", [daily("2026-12-24")])
        with patch.object(self.index, "_lock") as lock, \
                patch.object(positions, "_file_signature", side_effect=AssertionError("cached summary must not stat sources")), \
                patch.object(positions, "_scan_file", side_effect=AssertionError("cached summary must not scan")):
            lock.__enter__.side_effect = AssertionError("cached summary must not acquire indexing lock")
            result = self.index.summary(["000001", "000002"], verify_files=False)
        self.assertTrue(result["cached"])
        self.assertEqual((result["indexed"], result["total"], result["unsynced"]), (1, 2, 1))
        self.assertEqual(result["daily_max"], "2026-12-23")
        self.assertEqual(self.index.summary(["000001"])["indexed"], 0)
        self.assertEqual(self.index.snapshot("000001")["daily_latest"], "2026-12-24")
        self.assertEqual(self.index.summary(["000001"], verify_files=False)["daily_max"], "2026-12-24")

    def test_cached_summary_is_read_only_and_uses_one_snapshot_query(self):
        self.synced(code="000001")
        self.synced("2026-12-24", code="000002")
        self.index.index_all(["000001", "000002"])
        original_connect = self.index._connect
        queries = []

        def traced_connect(create=True):
            self.assertFalse(create, "summary must not request a writer")
            connection = original_connect(create=create)
            connection.set_trace_callback(queries.append)
            return connection

        with patch.object(self.index, "_connect", side_effect=traced_connect):
            result = self.index.summary(["000001"], verify_files=False)
        self.assertEqual((result["indexed"], result["daily_max"]), (1, "2026-12-23"))
        self.assertEqual(len([query for query in queries if query.lstrip().upper().startswith("SELECT")]), 1)
        self.assertFalse(any(query.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE")) for query in queries))

    def test_cached_summary_reads_committed_snapshot_during_writer_and_index_lock(self):
        self.synced(code="000001")
        self.synced(code="000002")
        self.index.index_all(["000001", "000002"])
        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.index._lock, self.index._initialization_lock, sqlite3.connect(self.index.path) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                writer.execute("BEGIN IMMEDIATE")
                for code, raw in writer.execute("SELECT code,snapshot FROM stock_positions").fetchall():
                    changed = json.loads(raw)
                    changed.update(daily_latest="2026-12-24", minute_latest="2026-12-24 15:00:00",
                                   minute_complete_date="2026-12-24", synced_through="2026-12-24")
                    writer.execute("UPDATE stock_positions SET snapshot=? WHERE code=?", (json.dumps(changed), code))
                # The writer and indexing lock are both held. A UI read must
                # finish promptly and see the previous complete pair of rows.
                before = executor.submit(self.index.summary, ["000001", "000002"], False).result(timeout=3)
                self.assertEqual((before["indexed"], before["daily_min"], before["daily_max"]),
                                 (2, "2026-12-23", "2026-12-23"))
                writer.commit()
                after = executor.submit(self.index.summary, ["000001", "000002"], False).result(timeout=3)
                self.assertEqual((after["indexed"], after["daily_min"], after["daily_max"]),
                                 (2, "2026-12-24", "2026-12-24"))

    def test_cached_summary_does_not_mix_rows_when_writer_commits_during_decode(self):
        for code in ("000001", "000002"):
            self.synced(code=code)
            self.index.snapshot(code)
        original_decode = positions._cached_snapshot
        committed = []

        def decode_and_commit(raw, code):
            result = original_decode(raw, code)
            if not committed:
                with sqlite3.connect(self.index.path) as writer:
                    for stock, saved in writer.execute("SELECT code,snapshot FROM stock_positions").fetchall():
                        changed = json.loads(saved)
                        changed["daily_latest"] = "2026-12-24"
                        writer.execute("UPDATE stock_positions SET snapshot=? WHERE code=?", (json.dumps(changed), stock))
                committed.append(True)
            return result

        with patch.object(positions, "_cached_snapshot", side_effect=decode_and_commit):
            before = self.index.summary(["000001", "000002"], verify_files=False)
        self.assertEqual((before["indexed"], before["daily_min"], before["daily_max"]),
                         (2, "2026-12-23", "2026-12-23"))
        after = self.index.summary(["000001", "000002"], verify_files=False)
        self.assertEqual((after["indexed"], after["daily_min"], after["daily_max"]),
                         (2, "2026-12-24", "2026-12-24"))

    def test_source_changing_during_read_retries_without_publishing_old_position(self):
        self.write("d", [daily(20261223)])
        original = positions._scan_file
        changed = []

        def mutate_once(path, period, code, signature):
            if not changed:
                self.write("d", [daily(20261224)])
                changed.append(True)
            return original(path, period, code, signature)

        with patch.object(positions, "_scan_file", side_effect=mutate_once):
            self.assertEqual(self.index.snapshot("000001")["daily_latest"], "2026-12-24")

    def test_threaded_access_and_reopened_instance_share_consistent_cache(self):
        self.synced()
        other = PositionIndex(self.settings)
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda index: (self.index if index % 2 else other).snapshot("000001"), range(12)))
        self.assertTrue(all(result == results[0] for result in results))
        with sqlite3.connect(self.index.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM stock_positions").fetchone()[0], 1)

    def test_simultaneous_first_open_across_instances_is_repeatable(self):
        self.synced()
        for attempt in range(12):
            settings = SimpleNamespace(**vars(self.settings))
            settings.kline_update_dir = self.root / ("parallel-open-" + str(attempt))
            indexes = [PositionIndex(settings) for _ in range(6)]
            self.assertTrue(all(index._initialization_lock is indexes[0]._initialization_lock for index in indexes))
            barrier = threading.Barrier(len(indexes))

            def open_together(index):
                barrier.wait(timeout=5)
                return index.snapshot("000001")

            with self.subTest(attempt=attempt), ThreadPoolExecutor(max_workers=6) as executor:
                snapshots = list(executor.map(open_together, indexes))
            self.assertTrue(all(snapshot == snapshots[0] for snapshot in snapshots))
            self.assertEqual(snapshots[0]["synced_through"], "2026-12-23")
            with sqlite3.connect(indexes[0].path) as connection:
                self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM stock_positions").fetchone()[0], 1)

    def test_wal_transition_retries_transient_lock_but_is_not_reapplied(self):
        self.synced()
        original_connect = sqlite3.connect
        transitions = []

        class BusyTransitionConnection(sqlite3.Connection):
            def execute(connection, statement, *args, **kwargs):
                if statement == "PRAGMA journal_mode=WAL":
                    transitions.append(statement)
                    if len(transitions) < 3:
                        raise sqlite3.OperationalError("database is locked")
                return super().execute(statement, *args, **kwargs)

        def connect(*args, **kwargs):
            return original_connect(*args, factory=BusyTransitionConnection, **kwargs)

        with patch.object(positions.sqlite3, "connect", side_effect=connect), \
                patch.object(positions.time, "sleep") as pause:
            self.assertEqual(self.index.snapshot("000001")["synced_through"], "2026-12-23")
            self.assertEqual(pause.call_count, 2)
            self.index.snapshot("000001")
            PositionIndex(self.settings).snapshot("000001")
        self.assertEqual(len(transitions), 3, "Existing WAL connections must not try to set journal mode again")

    def test_wal_transition_retry_limit_preserves_error(self):
        self.synced()
        original_connect = sqlite3.connect
        transitions = []

        class LockedTransitionConnection(sqlite3.Connection):
            def execute(connection, statement, *args, **kwargs):
                if statement == "PRAGMA journal_mode=WAL":
                    transitions.append(statement)
                    raise sqlite3.OperationalError("database is locked")
                return super().execute(statement, *args, **kwargs)

        def connect(*args, **kwargs):
            return original_connect(*args, factory=LockedTransitionConnection, **kwargs)

        with patch.object(positions.sqlite3, "connect", side_effect=connect), \
                patch.object(positions.time, "sleep") as pause:
            with self.assertRaisesRegex(PositionIndexError, "database is locked"):
                self.index.snapshot("000001")
        self.assertEqual(len(transitions), 5)
        self.assertEqual(pause.call_count, 4)
        self.assertEqual(self.index.summary(["000001"], verify_files=False)["indexed"], 0)

    def test_index_all_cancellation_keeps_committed_progress_and_can_resume(self):
        for code in ("000001", "000002", "000003"):
            self.synced(code=code)
        cancel = threading.Event()
        updates = []

        def progress(done, total, result):
            updates.append((done, total, result["code"]))
            cancel.set()

        result = self.index.index_all(["000003", "000001", "000002"], cancel, progress)
        self.assertEqual((result["processed"], result["indexed"], result["cancelled"]), (1, 1, True))
        self.assertEqual(updates, [(1, 3, "000001")])
        self.assertEqual(self.index.summary(["000001", "000002", "000003"])["indexed"], 1)
        resumed = self.index.index_all(["000001", "000002", "000003"])
        self.assertEqual(resumed["indexed"], 3)
        self.assertFalse(resumed["cancelled"])

    def test_index_all_reports_failed_stock_and_continues(self):
        self.write("d", [daily(20261223)], code="000001", period_bad=True)
        (self.daily / "000001_kline.json").write_text("invalid json", encoding="utf-8")
        self.synced(code="000002")
        progress = []
        result = self.index.index_all(["000001", "000002"], progress=lambda *args: progress.append(args))
        self.assertEqual((result["indexed"], result["failed"], result["processed"]), (1, 1, 2))
        self.assertEqual(result["errors"][0]["code"], "000001")
        self.assertIn("error", progress[0][2])
        self.assertEqual(progress[1][2]["synced_through"], "2026-12-23")

    def test_coverage_filters_dates_and_preserves_partial_slot_masks(self):
        self.write("d", [daily(20261222), daily(20261223), daily(20261224)])
        self.write("15m", full_day("2026-12-22") + [minute("2026-12-23", "09:45:00"), minute("2026-12-23", "15:00:00")])
        self.assertEqual(self.index.coverage("000001", "2026-12-23", "2026-12-24"), {
            "daily_dates": ["2026-12-23", "2026-12-24"], "minute_masks": {"2026-12-23": 1 | (1 << 15)}})

    def test_invalid_request_never_creates_index(self):
        with self.assertRaises(ValueError):
            self.index.snapshot("../bad")
        with self.assertRaises(ValueError):
            self.index.coverage("000001", "20261223", "2026-12-24")
        with self.assertRaises(ValueError):
            self.index.coverage("000001", "2026-12-25", "2026-12-24")
        self.assertFalse(self.settings.kline_update_dir.exists())


if __name__ == "__main__":
    unittest.main()
