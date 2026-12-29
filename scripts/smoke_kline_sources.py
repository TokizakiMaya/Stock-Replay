"""Opt-in network smoke test: one stock, temporary update files, no history writes."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
from datetime import timedelta

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings, load_settings
from app.data import Repository
from app.kline_update import KlineUpdateService, china_today


def verify_sync(project, code):
    """Read existing history; put paired updates and checkpoints in a temp dir."""
    existing = load_settings()
    with tempfile.TemporaryDirectory(prefix="kline-sync-smoke-") as directory:
        root = Path(directory)
        settings = Settings(history_dirs=existing.history_dirs, history_15m_dirs=existing.history_15m_dirs,
                            tick_root=existing.tick_root, cache_dir=root / "cache",
                            paper_db=root / "paper.sqlite3", kline_update_dir=root / "updates",
                            kline_project_dir=project, kline_python=Path(sys.executable))
        repo = Repository(settings)
        service = KlineUpdateService(settings, repo)
        try:
            before = service.positions.snapshot(code)
            print(json.dumps({"before": {key: value for key, value in before.items() if key != "signatures"}},
                             ensure_ascii=False), flush=True)
            job = service.start_sync("selected", [code])
            service.thread.join(timeout=200)
            final = service.get(job["id"])
            partial = bool(final.get("results") and final["results"][0].get("partial_sync"))
            if service.thread.is_alive() or (final["status"] != "completed" and not partial):
                raise RuntimeError(json.dumps(final, ensure_ascii=False))
            after = service.positions.snapshot(code)
            assert repo.daily(code)["rows"][-1]["date"] == after["daily_latest"]
            assert repo.intraday(code)["rows"][-1]["time"] == after["minute_latest"]
            for period in ("d", "15m"):
                assert before["signatures"][period][:-1] == after["signatures"][period][:-1], "Original history changed"
            if not partial:
                service.fetcher = lambda *args: (_ for _ in ()).throw(AssertionError("Unchanged target must skip network"))
                second = service.start_sync("selected", [code], target_date=job["target_date"])
                service.thread.join(timeout=10)
                repeated = service.get(second["id"])
                assert repeated["status"] == "completed" and repeated["empty"] == 1, repeated
            else:
                assert not (root / "updates" / "sync_state" / (code + ".json")).exists(), "Pending tail was incorrectly marked complete"
            report = {"target_date": job["target_date"], "result": final["results"][0],
                      "repeat_skipped_network": not partial, "original_history_unchanged": True}
            print(json.dumps(report, ensure_ascii=False), flush=True)
            artifacts = ROOT / "artifacts"
            artifacts.mkdir(exist_ok=True)
            (artifacts / "kline-sync-smoke.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            service.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path("D:/work/python_work/stock_tool"))
    parser.add_argument("--code", default="000001")
    parser.add_argument("--sync", action="store_true", help="Validate incremental paired updates against existing local history")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if args.sync:
        return verify_sync(args.project, args.code)
    reports = []
    with tempfile.TemporaryDirectory(prefix="kline-sources-smoke-") as directory:
        root = Path(directory)
        settings = Settings(history_dirs=[root / "history"], history_15m_dirs=[],
                            tick_root=root / "ticks", cache_dir=root / "cache",
                            paper_db=root / "paper.sqlite3", kline_update_dir=root / "updates",
                            kline_project_dir=args.project, kline_python=Path(sys.executable))
        repository = Repository(settings)
        service = KlineUpdateService(settings, repository)
        try:
            for period, start, end in (("d", "2025-09-01", "2025-09-05"),
                                       ("15m", "2025-09-01", (china_today() - timedelta(days=1)).isoformat())):
                print("Fetching {} {} through real worker...".format(args.code, period), flush=True)
                job = service.start(period, "selected", [args.code], start, end)
                service.thread.join(timeout=200)
                if service.thread.is_alive():
                    raise RuntimeError("Smoke job timed out")
                result = service.get(job["id"])
                if result["status"] != "completed" or result["succeeded"] != 1:
                    raise RuntimeError(json.dumps(result, ensure_ascii=False))
                saved = json.loads((root / "updates" / period / (args.code + "_kline.json")).read_text(encoding="utf-8"))
                chart = repository.daily(args.code) if period == "d" else repository.intraday(args.code)
                assert len(chart["rows"]) == len(saved["data"]), "Chart lost saved rows"
                expected_volume = saved["data"][0]["volume"] / (100 if period == "15m" else 1)
                assert abs(chart["rows"][-1]["volume"] - expected_volume) < 0.000001, "Volume unit mismatch"
                reports.append({"period": period, "code": args.code, "source": saved["source"],
                                "rows": len(chart["rows"]), "result": result["results"][0]})
                print(json.dumps(reports[-1], ensure_ascii=False), flush=True)
        finally:
            service.close()
    artifacts = ROOT / "artifacts"
    artifacts.mkdir(exist_ok=True)
    (artifacts / "kline-sources-smoke.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Both upstream providers passed; temporary market files removed.", flush=True)


if __name__ == "__main__":
    main()
