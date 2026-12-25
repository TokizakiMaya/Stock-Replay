"""Run the frozen volume-timing study against read-only local JSON data.

Each stock is committed atomically. A matching manifest permits a restart;
changed inputs or engine code require a new output directory.
"""
import argparse
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
from pathlib import Path
import platform
import random
import re
import shutil
import sqlite3
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import load_settings
from app.analysis01.engine import OUTPUT_FIELDS, analyze_stock

TEXT_FIELDS = set(("code name date source pattern mask first_time first_direction "
                   "price_state quality partition target_1 target_2 target_3 target_5 target_10 "
                   "reason_1 reason_2 reason_3 reason_5 reason_10").split())
INT_FIELDS = set(("eligible decay break_event_low close_below_event_low "
                  "trigger_count trigger_segments repeat5 streak").split())


def dump(path, payload):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(settings):
    inputs, codes = [], set()
    for kind, directories in (("daily", settings.history_dirs), ("minute", settings.history_15m_dirs)):
        for directory in directories:
            if not directory.is_dir():
                raise FileNotFoundError("Configured input directory missing: " + str(directory))
            for path in sorted(directory.glob("*_kline.json")):
                if not re.fullmatch(r"[0-9]{6}_kline\.json", path.name):
                    continue
                stat = path.stat()
                inputs.append({"kind": kind, "path": str(path), "bytes": stat.st_size,
                               "mtime_ns": stat.st_mtime_ns})
                if kind == "minute":
                    codes.add(path.name[:6])
    return inputs, sorted(codes)


def aggregate_diagnostics(connection):
    totals, nested, errors = Counter(), {}, []
    for code, encoded in connection.execute("SELECT code,diagnostics FROM completed ORDER BY code"):
        diagnostic = json.loads(encoded)
        for key, value in diagnostic.items():
            if key in ("code", "calendar_days"):
                continue
            if isinstance(value, (int, float)):
                totals[key] += value
            elif key == "file_errors":
                errors.extend({"code": code, **item} for item in value)
            elif isinstance(value, dict):
                if key == "outcome_reasons":
                    for horizon, counts in value.items():
                        nested.setdefault(key + "_" + horizon, Counter()).update(counts)
                else:
                    nested.setdefault(key, Counter()).update(value)
    return {"totals": dict(totals), **{key: dict(value) for key, value in nested.items()},
            "file_errors": errors, "file_error_count": len(errors)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/analysis01/full")
    parser.add_argument("--calendar", type=Path, default=ROOT / "artifacts/analysis01/calendar.json")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--thresholds", type=float, nargs="+", default=[1.5, 2., 3.])
    parser.add_argument("--codes", nargs="+", help="Explicit stock codes for a pilot only")
    parser.add_argument("--limit", type=int, help="Deterministic seeded pilot size, never a full run")
    args = parser.parse_args()
    if args.workers < 1 or args.workers > 16:
        parser.error("workers must be in 1..16")
    settings = load_settings(args.config)
    calendar_document = json.loads(args.calendar.read_text(encoding="utf-8"))
    calendar = calendar_document["dates"] if isinstance(calendar_document, dict) else calendar_document
    inputs, universe = inventory(settings)
    codes = universe
    if args.codes:
        codes = sorted(set(args.codes))
        if not set(codes).issubset(universe):
            parser.error("pilot code has no minute file")
    if args.limit:
        codes = sorted(random.Random(20261224).sample(codes, min(args.limit, len(codes))))
    output = args.output.resolve()
    for source in settings.history_dirs + settings.history_15m_dirs:
        if output == source or source in output.parents:
            parser.error("output must be outside all input directories")
    output.mkdir(parents=True, exist_ok=True)
    specification = {
        "version": 1, "calendar_sha256": digest(args.calendar),
        "engine_sha256": digest(ROOT / "app/analysis01/engine.py"),
        "contract_sha256": digest(ROOT / "docs/analysis-01-execution-contract.md"),
        "inputs": inputs, "source_fingerprint_method": "path, byte size and mtime_ns; not full content hashes",
        "history_dirs": list(map(str, settings.history_dirs)),
        "minute_dirs": list(map(str, settings.history_15m_dirs)),
        "universe_count": len(universe), "codes": codes, "thresholds": args.thresholds,
        "baseline": 20, "seed": 20261224, "pilot": codes != universe,
        "early_window": "09:45 and 10:00 close labels inclusive", "fields": OUTPUT_FIELDS,
    }
    manifest_file = output / "manifest.json"
    if manifest_file.exists():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if manifest["specification"] != specification:
            raise RuntimeError("Input/engine/parameters changed. Use a new output directory.")
    else:
        import numpy
        manifest = {"started_utc": datetime.now(timezone.utc).isoformat(),
                    "python": platform.python_version(), "numpy": numpy.__version__,
                    "specification": specification}
        dump(manifest_file, manifest)
        dump(output / "calendar.json", calendar_document)
    database = output / "observations.sqlite"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    fields = ",".join('"{}" {}'.format(field, "TEXT" if field in TEXT_FIELDS else "INTEGER" if field in INT_FIELDS else "REAL") for field in OUTPUT_FIELDS)
    connection.execute("CREATE TABLE IF NOT EXISTS observations ({})".format(fields))
    connection.execute("CREATE TABLE IF NOT EXISTS completed (code TEXT PRIMARY KEY, row_count INTEGER, diagnostics TEXT)")
    connection.execute("CREATE TABLE IF NOT EXISTS failures (code TEXT PRIMARY KEY, error TEXT)")
    connection.commit()
    completed = {row[0] for row in connection.execute("SELECT code FROM completed")}
    pending_codes = [code for code in codes if code not in completed]
    if pending_codes and shutil.disk_usage(output).free < 12 * 1024**3:
        raise RuntimeError("At least 12 GiB free space required before this batch.")
    total_rows = connection.execute("SELECT COALESCE(SUM(row_count),0) FROM completed").fetchone()[0]
    insert = "INSERT INTO observations ({}) VALUES ({})".format(
        ",".join('"' + field + '"' for field in OUTPUT_FIELDS), ",".join("?" for _ in OUTPUT_FIELDS))
    started, last_progress = time.monotonic(), 0
    initial_completed, failed = len(completed), 0

    def progress(status, current=None):
        payload = {"status": status, "stocks_completed": len(completed), "stocks_total": len(codes),
                   "failed_this_run": failed, "rows": total_rows, "last_code": current,
                   "seconds_this_run": round(time.monotonic() - started, 1),
                   "database_bytes": database.stat().st_size,
                   "updated_utc": datetime.now(timezone.utc).isoformat()}
        dump(output / "progress.json", payload)
        print(json.dumps(payload), flush=True)

    progress("running")
    iterator = iter(pending_codes)
    with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as executor:
        futures = {}

        def submit():
            code = next(iterator, None)
            if code is not None:
                future = executor.submit(analyze_stock, code, specification["history_dirs"],
                                         specification["minute_dirs"], calendar, tuple(args.thresholds), 20)
                futures[future] = code
                return True
            return False

        for _ in range(args.workers * 2):
            if not submit():
                break
        while futures:
            done, _ = wait(futures, return_when=FIRST_COMPLETED)
            for future in done:
                code = futures.pop(future)
                try:
                    result = future.result()
                    rows = result["rows"]
                    with connection:
                        connection.executemany(insert, [tuple(row.get(field) for field in OUTPUT_FIELDS) for row in rows])
                        connection.execute("INSERT INTO completed VALUES (?,?,?)", (
                            code, len(rows), json.dumps(result["diagnostics"], ensure_ascii=False, allow_nan=False)))
                        connection.execute("DELETE FROM failures WHERE code=?", (code,))
                    total_rows += len(rows)
                    completed.add(code)
                except Exception:
                    failed += 1
                    with connection:
                        connection.execute("INSERT OR REPLACE INTO failures VALUES (?,?)", (code, traceback.format_exc()))
                submit()
                if time.monotonic() - last_progress >= 20:
                    progress("running", code)
                    last_progress = time.monotonic()
    progress("indexing")
    connection.execute("CREATE INDEX IF NOT EXISTS observations_threshold_date ON observations(threshold,eligible,date,code)")
    connection.commit()
    diagnostics = aggregate_diagnostics(connection)
    diagnostics["stocks_total"] = len(codes)
    diagnostics["stocks_completed"] = len(completed)
    diagnostics["failures"] = [dict(code=code, error=error) for code, error in connection.execute("SELECT code,error FROM failures")]
    dump(output / "diagnostics.json", diagnostics)
    changed_inputs, changed_universe = inventory(settings)
    if changed_inputs != inputs or changed_universe != universe:
        progress("inputs_changed")
        raise RuntimeError("Source files changed during the run; results must not be reported as a frozen snapshot.")
    integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError("SQLite check failed: " + str(integrity))
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    status = "complete" if len(completed) == len(codes) and not diagnostics["failures"] else "incomplete"
    manifest.update({"status": status, "finished_utc": datetime.now(timezone.utc).isoformat(),
                     "stocks_completed": len(completed), "rows": total_rows, "sqlite_quick_check": integrity,
                     "source_stats_unchanged_after_run": True,
                     "runner_sha256": digest(Path(__file__)),
                     "additional_stocks_this_run": len(completed) - initial_completed})
    dump(manifest_file, manifest)
    progress(status)
    if status != "complete":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
