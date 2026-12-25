"""Real browser smoke test. Start run.py first; requires Playwright + Edge."""

import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--channel", default="msedge")
    args = parser.parse_args()
    artifacts = Path(__file__).resolve().parents[1] / "artifacts"
    artifacts.mkdir(exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1080}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_function("""() => {
            const node = document.getElementById('daily-chart');
            const chart = node && window.echarts && echarts.getInstanceByDom(node);
            return chart && chart.getOption().series.some(s => s.type === 'candlestick' && s.data.length > 100);
        }""", timeout=120000)
        page.screenshot(path=str(artifacts / "daily-desktop.png"), full_page=True)
        page.locator("#daily-date").fill("2025-09-01")
        page.locator("#daily-date").press("Tab")
        page.wait_for_function("document.getElementById('quote-context').textContent.includes('2025-09-01')")
        point = page.evaluate("""() => {
            const chart = echarts.getInstanceByDom(document.getElementById('daily-chart'));
            const option = chart.getOption();
            const index = option.xAxis[0].data.indexOf('2025-09-01');
            const candle = option.series[0].data[index];
            const position = chart.convertToPixel({seriesIndex:0}, [index, (candle[0]+candle[1])/2]);
            const box = document.getElementById('daily-chart').getBoundingClientRect();
            return {x: box.x+position[0], y:box.y+position[1]};
        }""")
        page.mouse.move(point["x"], point["y"])
        page.wait_for_timeout(200)
        assert "2025-09-01" in page.locator("#quote-context").inner_text()
        with page.expect_response(lambda response: response.url.endswith("/api/replays") and response.request.method == "POST", timeout=60000) as captured:
            page.mouse.dblclick(point["x"], point["y"])
        assert captured.value.ok and captured.value.json()["date"] == "2025-09-01"
        page.locator("#tab-replay").click()
        date_field = page.locator("#replay-date")
        if date_field.evaluate("node => node.tagName") == "SELECT":
            date_field.select_option("2025-09-01")
        else:
            date_field.fill("2025-09-01")
        with page.expect_response(lambda response: response.url.endswith("/api/replays") and response.request.method == "POST", timeout=60000) as captured:
            page.locator("#load-replay").click()
        loaded = captured.value.json()
        assert captured.value.ok, loaded
        assert loaded["cursor"] == 0 and loaded["comparison"] is None, loaded

        def control(selector, action):
            with page.expect_response(lambda response: "/control" in response.url and response.request.method == "POST"
                                      and response.request.post_data_json.get("action") == action, timeout=30000) as response:
                page.locator(selector).click()
            result = response.value.json()
            assert response.value.ok, result
            return result

        stepped = control("#step-next", "step")
        assert stepped["cursor"] == 1
        ended = control("#replay-end", "end")
        assert ended["summary"]["volume"] == 624113, ended["summary"]
        assert ended["summary"]["low"] == 16.08
        assert ended["comparison"]["historical"]["low"] == 16.06
        page.wait_for_timeout(700)
        page.screenshot(path=str(artifacts / "replay-desktop.png"), full_page=True)
        reset = control("#replay-reset", "reset")
        assert reset["points"] == [] and reset["comparison"] is None
        assert page.locator("#comparison-panel").is_hidden()
        page.wait_for_function("document.getElementById('replay-chart').dataset.visiblePoints === '0'")
        page.locator("#seek-time").fill("10:15:00")
        morning = control("#seek-button", "seek")
        assert morning["time"] == "10:15:00"
        assert all(point["time"] <= "10:15:00" for point in morning["points"])
        page.wait_for_function("n => Number(document.getElementById('replay-chart').dataset.visiblePoints) === n", arg=morning["cursor"])
        control("#replay-end", "end")
        again = control("#seek-button", "seek")
        assert morning["summary"] == again["summary"] and morning["minutes"] == again["minutes"]
        assert page.locator("#comparison-panel").is_hidden()
        with page.expect_response(lambda response: "/control" in response.url and response.request.post_data_json.get("action") == "progress") as captured:
            page.locator("#replay-progress").evaluate("node => {node.value = '300'; node.dispatchEvent(new Event('input', {bubbles:true})); node.dispatchEvent(new Event('change', {bubbles:true}));}")
        dragged = captured.value.json()
        assert abs(dragged["progress"] - .3) < .001
        assert dragged["comparison"] is None
        with page.expect_response(lambda response: "/control" in response.url and response.request.post_data_json.get("action") == "speed") as captured:
            page.locator("#replay-speed").select_option("60")
        assert captured.value.json()["speed"] == 60
        playing = control("#play-toggle", "play")
        assert playing["status"] == "playing"
        page.wait_for_timeout(800)
        paused = control("#play-toggle", "pause")
        assert paused["status"] == "paused"
        assert paused["cursor"] < paused["total"]
        control("#play-toggle", "play")
        with page.expect_response(lambda response: "/control" in response.url and response.request.post_data_json.get("action") == "pause") as captured:
            page.locator("#tab-daily").click()
        assert captured.value.json()["status"] == "paused"
        page.locator("#tab-replay").click()
        page.locator("#replay-date").fill("2026-12-15")
        with page.expect_response(lambda response: response.url.endswith("/api/replays") and response.request.method == "POST") as captured:
            page.locator("#load-replay").click()
        assert captured.value.status == 404
        assert page.locator("#notice").is_visible()
        assert page.locator("#play-toggle").is_disabled()
        page.locator("#replay-date").fill("2025-09-01")
        with page.expect_response(lambda response: response.url.endswith("/api/replays") and response.request.method == "POST"):
            page.locator("#load-replay").click()
        control("#replay-end", "end")
        page.set_viewport_size({"width": 430, "height": 932})
        page.wait_for_timeout(500)
        page.screenshot(path=str(artifacts / "replay-mobile.png"), full_page=True)
        width = page.evaluate("({document: document.documentElement.scrollWidth, viewport: innerWidth})")
        assert width["document"] <= width["viewport"] + 2, width
        axis = page.evaluate("""() => {
            const option = echarts.getInstanceByDom(document.getElementById('replay-chart')).getOption();
            return {min: option.yAxis[0].min, max: option.yAxis[0].max, interval: option.yAxis[0].interval};
        }""")
        assert abs((axis["min"] + axis["max"]) / 2 - 16.66) < 1e-6
        assert abs(axis["interval"] * 4 - axis["max"] + axis["min"]) < 1e-6
        page.locator("#stock-search").fill("000001")
        page.wait_for_selector("#search-results button")
        with page.expect_response(lambda response: "/api/stocks/000001/klines?period=d" in response.url):
            page.locator("#search-results button").first.click()
        page.wait_for_function("document.getElementById('stock-code').textContent === '000001' && document.getElementById('playback-status').textContent === '已暂停'", timeout=60000)
        assert "平安" in page.locator("#stock-name").inner_text()
        assert page.locator("#comparison-panel").is_hidden()
        assert not errors, errors
        print(json.dumps({"browser": browser.version, "page_errors": errors,
                          "sample_records": ended["total"], "summary": ended["summary"],
                          "mobile_width": width, "screenshots": str(artifacts)}, ensure_ascii=True, indent=2))
        browser.close()


if __name__ == "__main__":
    main()
