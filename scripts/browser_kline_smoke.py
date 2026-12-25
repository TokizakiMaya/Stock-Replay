"""Verify actual 15-minute data, period changes and stock navigation in Edge."""

import argparse
import json
from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import load_settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--channel", default="msedge")
    parser.add_argument("--config", help="与网页服务相同的 JSON 配置文件")
    args = parser.parse_args()
    settings = load_settings(args.config)
    artifacts = Path(__file__).resolve().parents[1] / "artifacts"
    artifacts.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1080})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(args.url, wait_until="domcontentloaded")

        def rendered(code, period):
            page.wait_for_function("""([code,period]) => {
                const el = document.getElementById('daily-chart');
                return el.dataset.code === code && el.dataset.renderedPeriod === period;
            }""", arg=[code, period], timeout=60000)

        rendered("002624", "d")
        with page.expect_response(lambda r: "/api/stocks/002624/klines?period=15m" in r.url) as captured:
            page.locator("#period-15m").click()
        payload = captured.value.json()
        assert captured.value.ok, payload
        rendered("002624", "15m")
        rows = payload["rows"]
        source_rows = {}
        for directory in settings.history_15m_dirs:
            path = directory / "002624_kline.json"
            if not path.is_file():
                continue
            document = json.loads(path.read_text(encoding="utf-8-sig"))
            assert document["volume_unit"] == "share"
            for row in document["data"]:
                source_rows[row["time"]] = row
        assert len(rows) == len(source_rows)
        assert [row["time"] for row in rows] == sorted(source_rows)
        for row in (rows[0], rows[len(rows)//2], rows[-1]):
            original = source_rows[row["time"]]
            assert abs(row["volume"] - original["volume"] / 100) < 1e-8
            for key in ("open", "high", "low", "close", "amount"):
                assert row[key] == original[key], (row["time"], key)
        assert all(len(values) == len(rows) for values in payload["indicators"].values())
        assert payload["price_basis"] == "不复权"
        assert "15" in page.locator("#quote-context").inner_text()
        assert "15:00" in page.locator("#quote-context").inner_text()
        assert "不复权" in page.locator("#kline-price-basis").inner_text()
        chart = page.evaluate("""() => {
            const chart = echarts.getInstanceByDom(document.getElementById('daily-chart'));
            const option = chart.getOption();
            return {dates: option.xAxis[0].data, bars: option.series[0].data.length};
        }""")
        assert chart["bars"] == len(rows)
        assert chart["dates"][0] != chart["dates"][1], "同日 K 线不能合并为一个日期点"
        page.screenshot(path=str(artifacts / "kline-15m-desktop.png"), full_page=True)

        neighbors = page.request.get(args.url + "/api/stocks/002624/neighbors").json()
        next_code = neighbors["next"]["code"]
        page.wait_for_function("!document.getElementById('stock-next').disabled")
        page.locator("#stock-next").click()
        rendered(next_code, "15m")
        page.wait_for_function("!document.getElementById('stock-prev').disabled")
        page.locator("#stock-prev").click()
        rendered("002624", "15m")
        # Real rapid UI clicks: a slow earlier response must not win.
        for selector in ("#period-daily", "#period-15m", "#period-daily", "#period-15m"):
            page.locator(selector).click()
        rendered("002624", "15m")
        page.wait_for_timeout(500)
        rendered("002624", "15m")
        page.locator("#daily-date").fill("2025-09-01")
        page.locator("#daily-date").press("Tab")
        page.wait_for_function("document.getElementById('quote-context').textContent.includes('2025-09-01')")
        point = page.evaluate("""() => {
            const chart = echarts.getInstanceByDom(document.getElementById('daily-chart'));
            const option = chart.getOption();
            const index = option.xAxis[0].data.findIndex(t => t.startsWith('2025-09-01 15:00'));
            const candle = option.series[0].data[index];
            const xy = chart.convertToPixel({seriesIndex:0}, [index,(candle[0]+candle[1])/2]);
            const box = document.getElementById('daily-chart').getBoundingClientRect();
            return {x:box.x+xy[0],y:box.y+xy[1]};
        }""")
        with page.expect_response(lambda r: r.url.endswith("/api/replays") and r.request.method == "POST") as replay:
            page.mouse.dblclick(point["x"], point["y"])
        assert replay.value.ok and replay.value.json()["date"] == "2025-09-01"
        page.wait_for_function("!document.getElementById('stock-next').disabled")
        page.locator("#stock-next").click()
        page.wait_for_function("""code => document.getElementById('stock-code').textContent === code &&
            document.getElementById('playback-status').textContent === '已暂停'""", arg=next_code)
        assert page.locator("#replay-date").input_value() == "2025-09-01"
        page.locator("#tab-daily").click()
        rendered(next_code, "15m")
        page.locator("#stock-search").fill("000001")
        page.locator("#stock-search").press("Enter")
        rendered("000001", "15m")
        page.wait_for_function("document.getElementById('stock-prev').disabled")
        assert not page.locator("#stock-next").is_disabled()
        page.set_viewport_size({"width": 430, "height": 932})
        page.wait_for_timeout(400)
        page.screenshot(path=str(artifacts / "kline-15m-mobile.png"), full_page=True)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 2")
        page.locator("#period-daily").click()
        rendered("000001", "d")
        # Missing period cannot leave another stock/period chart behind.
        page.route("**/api/stocks/000001/klines?period=15m", lambda route: route.fulfill(status=404, content_type="application/json", body=json.dumps({"detail":"测试：没有 15 分钟记录"})))
        page.locator("#period-15m").click()
        page.wait_for_function("document.getElementById('daily-loading').textContent.includes('测试：没有 15 分钟记录')")
        assert page.locator("#daily-chart").get_attribute("data-rendered-period") in (None, "")
        assert page.locator("#quote-price").inner_text() == "—"
        page.unroute("**/api/stocks/000001/klines?period=15m")
        page.locator("#period-daily").click()
        rendered("000001", "d")
        assert not errors, errors
        print(json.dumps({"records":len(rows),"range":[rows[0]["time"],rows[-1]["time"]],
                          "next_stock":next_code,"page_errors":errors,"mobile_overflow":False,
                          "period_switch":True,"missing_period_recovery":True}, ensure_ascii=True, indent=2))
        browser.close()


if __name__ == "__main__":
    main()
