"""Opt-in real network timing with original files read-only and temporary outputs."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import Settings, load_settings
from app.data import Repository
from app.kline_update import KlineUpdateService


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codes", default="000001,000002,000006,000007,000009")
    args = parser.parse_args()
    codes = list(dict.fromkeys(args.codes.split(",")))
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    existing = load_settings()
    with tempfile.TemporaryDirectory(prefix="kline-benchmark-") as directory:
        root = Path(directory)
        settings = Settings(history_dirs=existing.history_dirs, history_15m_dirs=existing.history_15m_dirs,
                            tick_root=existing.tick_root, cache_dir=root / "cache",
                            paper_db=root / "paper.sqlite3", kline_update_dir=root / "updates",
                            kline_project_dir=existing.kline_project_dir, kline_python=Path(sys.executable))
        repo = Repository(settings)
        service = KlineUpdateService(settings, repo)
        try:
            before = {code: service.positions.snapshot(code) for code in codes}
            repo.catalog()
            service.check()
            timings = []
            original = service.fetcher

            def timed_fetch(code, period, start, end, cancel):
                begin = time.perf_counter()
                result = original(code, period, start, end, cancel)
                item = {"code": code, "period": period, "start": start, "end": end,
                        "seconds": round(time.perf_counter() - begin, 4),
                        "pid": service._worker.process.pid, "rows": len(result["data"])}
                if period == "15m":
                    item.update({key: result["coverage"][key] for key in
                                 ("requested_bars", "returned_bars", "request_count")})
                timings.append(item)
                print(json.dumps(item), flush=True)
                return result

            service.fetcher = timed_fetch
            begin = time.perf_counter()
            job = service.start_sync("selected", codes)
            service.thread.join(timeout=240)
            if service.thread.is_alive():
                raise RuntimeError("Benchmark timed out")
            elapsed = time.perf_counter() - begin
            final = service.get(job["id"])
            if final["status"] != "completed":
                raise RuntimeError(json.dumps(final, ensure_ascii=False))
            for code in codes:
                after = service.positions.snapshot(code)
                assert after["daily_latest"] == after["minute_complete_date"]
                for period in ("d", "15m"):
                    assert before[code]["signatures"][period][:-1] == after["signatures"][period][:-1]
            assert len({item["pid"] for item in timings}) == 1, "Worker was not reused"
            report = {"stocks": len(codes), "seconds": round(elapsed, 4),
                      "seconds_per_stock": round(elapsed / len(codes), 4), "timings": timings,
                      "original_history_unchanged": True, "worker_reused": True}
            (ROOT / "artifacts").mkdir(exist_ok=True)
            (ROOT / "artifacts" / "kline-sync-benchmark.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False), flush=True)
        finally:
            service.close()


if __name__ == "__main__":
    main()
