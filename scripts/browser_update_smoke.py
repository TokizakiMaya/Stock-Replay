"""Exercise the update page against a real temporary API with synthetic downloads.

Run with a Python that has Playwright installed. The API runs in .venv.
No real market requests or writes to configured market directories occur.
"""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def serve(root, port):
    import uvicorn
    from app.config import Settings
    from app.main import create_app
    from app.kline_update import UpdateCancelled, atomic_json
    import app.kline_update as updater
    from tests.test_kline_sync import daily_row, minute_rows, document

    updater.sync_target_date = lambda at=None: date(2025, 9, 3)
    for code in ("000001", "000002"):
        atomic_json(root / "history" / (code + "_kline.json"),
                    document(code, "d", [daily_row("2025-09-01")]))
        atomic_json(root / "minute" / (code + "_kline.json"),
                    document(code, "15m", minute_rows("2025-09-01") +
                             (minute_rows("2025-09-02") if code == "000001" else [])))

    settings = Settings(history_dirs=[root / "history"], history_15m_dirs=[root / "minute"],
                        tick_root=root / "ticks", cache_dir=root / "cache",
                        paper_db=root / "paper.sqlite3", kline_update_dir=root / "updates",
                        kline_project_dir=root / "fixture-provider")
    app = create_app(settings)
    service = app.state.update_service
    service.check = lambda: {"project_available": True, "dependencies": {
        "d": {"available": True, "message": "浏览器验收 · 合成数据"},
        "15m": {"available": True, "message": "新浪 15 分钟 · 按本地截止日期估算所需根数。"}}}
    calls, requests = {}, []

    def fetch(code, period, start, end, cancel):
        key = (code, period)
        calls[key] = calls.get(key, 0) + 1
        requests.append({"code": code, "period": period, "start": start, "end": end})
        if code == "000002" and period == "15m" and calls[key] == 1:
            raise ValueError("验收用新浪临时失败，两个周期均未提交，请重试")
        if code == "000003":
            cancel.wait(45)
            raise UpdateCancelled()
        days = [day for day in ("2025-09-01", "2025-09-02", "2025-09-03") if start <= day <= end]
        if code == "000005" and period == "d" and calls[key] == 1:
            days = [day for day in days if day < "2025-09-03"]
        if code == "000004" and period == "15m":
            days = ["2025-09-03"]
        rows = [daily_row(day) for day in days] if period == "d" else [row for day in days for row in minute_rows(day)]
        return document(code, period, rows, available_start="2025-09-03 09:45:00" if code == "000004" else "2025-09-01 09:45:00")

    service.fetcher = fetch
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))

    @app.post("/__test_shutdown")
    def shutdown():
        server.should_exit = True
        return {"stopping": True}

    @app.get("/__test_requests")
    def request_history():
        return {"requests": requests}

    server.run()


def verify(url, channel):
    from playwright.sync_api import sync_playwright, expect

    artifacts = ROOT / "artifacts"
    artifacts.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel, headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1050})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url + "/update")
            expect(page.locator("#start-update")).to_be_enabled()
            expect(page.locator("#scope")).to_have_value("all")
            expect(page.locator("#start-update")).to_contain_text("一键同步全部本地股票")
            expect(page.locator("#period, #start, #end")).to_have_count(0)
            expect(page.locator("#sync-target")).to_have_text("2025-09-03")
            expect(page.locator("#positions-coverage")).to_have_text("已核验 2 / 2 只股票", timeout=30000)
            page.click("#start-update")
            expect(page.locator("#job-status")).to_have_text("部分未同步", timeout=15000)
            expect(page.locator("#succeeded")).to_have_text("1")
            expect(page.locator("#failed")).to_have_text("1")
            assert page.request.get(url + "/api/stocks/000002/daily").json()["rows"][-1]["date"] == "2025-09-01"
            assert page.request.get(url + "/api/stocks/000002/klines?period=15m").json()["rows"][-1]["time"] == "2025-09-01 15:00:00"
            page.click("#retry")
            expect(page.locator("#job-status")).to_have_text("同步完成", timeout=15000)
            expect(page.locator("#progress-count")).to_have_text("1 / 1")
            expect(page.locator("#view-klines")).to_have_attribute("href", "/?code=000002&period=d")
            expect(page.locator("#results")).to_contain_text("2025-09-03 15:00:00")
            page.reload()
            expect(page.locator("#job-status")).to_have_text("同步完成")
            expect(page.locator("#synced-position")).to_have_text("2025-09-03", timeout=30000)
            page.screenshot(path=str(artifacts / "update-desktop.png"), full_page=True)
            page.click("#view-klines")
            page.wait_for_function("document.getElementById('daily-chart').dataset.code === '000002' && document.getElementById('daily-chart').dataset.renderedPeriod === 'd'")
            page.goto(url + "/update")
            expect(page.locator("#start-update")).to_be_enabled()
            requests_before = page.request.get(url + "/__test_requests").json()["requests"]
            first_stock_requests = [request for request in requests_before if request["code"] == "000001"]
            assert first_stock_requests == [
                {"code": "000001", "period": "d", "start": "2025-09-01", "end": "2025-09-03"},
                {"code": "000001", "period": "15m", "start": "2025-09-02", "end": "2025-09-03"}], first_stock_requests
            page.click("#start-update")
            expect(page.locator("#job-status")).to_have_text("同步完成", timeout=15000)
            expect(page.locator("#empty")).to_have_text("2")
            expect(page.locator("#succeeded")).to_have_text("0")
            assert page.request.get(url + "/__test_requests").json()["requests"] == requests_before
            page.goto(url + "/update?code=000003")
            expect(page.locator("#start-update")).to_be_enabled()
            expect(page.locator("#scope")).to_have_value("selected")
            expect(page.locator("#codes")).to_have_value("000003")
            page.click("#start-update")
            expect(page.locator("#job-status")).to_have_text("正在同步", timeout=10000)
            page.reload()
            expect(page.locator("#job-status")).to_have_text("正在同步")
            page.click("#cancel")
            expect(page.locator("#job-status")).to_have_text("已停止", timeout=10000)
            expect(page.locator("#retry")).to_be_visible()
            expect(page.locator("#progress-count")).to_have_text("0 / 1")
            page.fill("#codes", "000004")
            page.click("#start-update")
            expect(page.locator("#job-status")).to_have_text("同步失败", timeout=15000)
            expect(page.locator("#results")).to_contain_text("缺口")
            expect(page.locator("#results")).to_contain_text("未同步")
            expect(page.locator("#succeeded")).to_have_text("0")
            expect(page.locator("#view-klines")).to_be_hidden()
            page.fill("#codes", "000005")
            page.click("#start-update")
            expect(page.locator("#job-status")).to_have_text("部分同步 · 待续接", timeout=15000)
            expect(page.locator("#view-klines")).to_have_attribute("href", "/?code=000005&period=d")
            expect(page.locator("#results")).to_contain_text("2025-09-02 15:00:00")
            expect(page.locator("#results")).to_contain_text("2025-09-03")
            assert page.request.get(url + "/api/stocks/000005/daily").json()["rows"][-1]["date"] == "2025-09-02"
            assert page.request.get(url + "/api/stocks/000005/klines?period=15m").json()["rows"][-1]["time"] == "2025-09-02 15:00:00"
            page.click("#retry")
            expect(page.locator("#job-status")).to_have_text("同步完成", timeout=15000)
            expect(page.locator("#view-klines")).to_have_attribute("href", "/?code=000005&period=d")
            expect(page.locator("#results")).to_contain_text("2025-09-03 15:00:00")
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator("#start-update")).to_be_enabled()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Mobile page overflows"
            page.screenshot(path=str(artifacts / "update-mobile.png"), full_page=True)
            assert not errors, errors
            jobs = page.request.get(url + "/api/kline-update/jobs").json()["jobs"]
            assert len(jobs) == 7, jobs
            assert all(job["mode"] == "sync" and job["period"] == "both" for job in jobs), jobs
            print(json.dumps({"browser": channel, "jobs": [j["status"] for j in jobs],
                              "page_errors": errors, "mobile_overflow": False,
                              "screenshots": ["artifacts/update-desktop.png", "artifacts/update-mobile.png"]}))
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--channel", default="msedge")
    args = parser.parse_args()
    if args.serve:
        return serve(args.serve, args.port)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="kline-browser-test-") as temporary:
        root = Path(temporary)
        with (root / "server.log").open("w+", encoding="utf-8") as log:
            process = subprocess.Popen([str(ROOT / ".venv/Scripts/python.exe"), str(Path(__file__).resolve()),
                                        "--serve", str(root), "--port", str(port)], cwd=str(ROOT),
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       env={**os.environ, "PYTHONUTF8": "1"},
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            try:
                url = "http://127.0.0.1:" + str(port)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError("Test API exited")
                    try:
                        with opener.open(url + "/api/status", timeout=1):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Test API did not start")
                verify(url, args.channel)
            except Exception:
                log.seek(0)
                print(log.read()[-5000:])
                raise
            finally:
                try:
                    request = urllib.request.Request(url + "/__test_shutdown", data=b"{}", method="POST")
                    with opener.open(request, timeout=3):
                        pass
                except OSError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                       capture_output=True, timeout=10)
                    else:
                        process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    main()
