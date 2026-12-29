import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from app import kline_provider as worker


def bar(day=20261225, **changes):
    return dict(day=day, open=10.0, high=12.0, low=9.0, close=11.0, volume=100.0, **changes)


def daily_provider(response=None, error=None):
    provider = SimpleNamespace()
    provider._parse_sohu_response = lambda raw: json.loads(raw)[0].get("hq", []) if json.loads(raw) else []

    def get(code, start, end, period):
        rows = []
        try:
            if error:
                raise OSError(error)
            rows = provider._parse_sohu_response(json.dumps(response))
        except Exception as exc:
            print("获取数据失败", str(exc))
        return SimpleNamespace(to_dict=lambda: {"code": code, "name": "测试股票", "data": rows})

    provider.get_kline_data = Mock(side_effect=get)
    return provider


def http_daily_provider():
    """Keep the original provider's URL/get/parser/model pattern in a fixture."""
    provider = SimpleNamespace(urllib=urllib)
    provider._parse_sohu_response = lambda raw: json.loads(raw)[0]["hq"]

    def get(code, start, end, period):
        url = "https://q.stock.sohu.com/hisHq?" + provider.urllib.parse.urlencode(
            {"code": "cn_" + code, "start": start, "end": end, "period": period})
        request = provider.urllib.request.Request(url, headers={"User-Agent": "provider-agent", "X-Test": "preserved"})
        rows = []
        try:
            with provider.urllib.request.urlopen(request, timeout=20) as response:
                rows = provider._parse_sohu_response(response.read().decode("utf-8"))
        except HTTPError as exc:
            print("HTTP错误", exc.code, exc.reason)
        except URLError as exc:
            print("网络错误", exc.reason)
        except Exception as exc:
            print("获取数据失败", str(exc))
        return SimpleNamespace(to_dict=lambda: {"code": code, "name": "原数据模型", "data": rows})

    provider.get_kline_data = Mock(side_effect=get)
    return provider


class KlineProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.project = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.today = patch.object(worker, "china_today", return_value=date(2026, 12, 29))
        self.today.start()
        self.addCleanup(self.today.stop)
        self.clock = 0.0
        self.monotonic = patch.object(worker.time, "monotonic", side_effect=lambda: self.clock)
        self.monotonic.start()
        self.addCleanup(self.monotonic.stop)
        def advance(seconds):
            self.clock += seconds
        self.sleep_patch = patch.object(worker.time, "sleep", side_effect=advance)
        self.sleep = self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def test_daily_preserves_units_filters_and_sorts(self):
        provider = daily_provider([{"code": "cn_000001", "status": 0, "hq": [bar(20261224), bar(20261225), bar(20261226)]}])
        with patch.object(worker, "_load_daily", return_value=provider):
            result = worker.fetch(self.project, "d", "000001", "2026-12-24", "2026-12-25")
        self.assertEqual([row["day"] for row in result["data"]], [20261225, 20261224])
        self.assertEqual(result["source"], "sohu")
        self.assertEqual(result["volume_unit"], "hand")
        provider.get_kline_data.assert_called_once_with("000001", "20261224", "20261225", period="d")

    def test_valid_empty_response_is_distinct_from_failure(self):
        for response in ([], [{"status": 0, "code": "cn_000001", "hq": []}]):
            with self.subTest(response=response):
                provider = daily_provider(response)
                with patch.object(worker, "_load_daily", return_value=provider):
                    result = worker.fetch(self.project, "d", "000001", "2026-12-26", "2026-12-27")
                self.assertEqual(result["data"], [])

    def test_swallowed_network_failure_is_reported(self):
        provider = daily_provider(error="connection timeout")
        with patch.object(worker, "_load_daily", return_value=provider), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "请求或解析失败"):
                worker.fetch(self.project, "d", "000001", "2026-12-24", "2026-12-25")

    def test_invalid_daily_payload_never_becomes_successful_empty(self):
        responses = [{}, [{"status": 1}], [{"status": 0, "hq": None}], [{"status": 0, "code": "cn_600000", "hq": []}]]
        for response in responses:
            with self.subTest(response=response):
                provider = daily_provider(response)
                original = provider._parse_sohu_response
                with patch.object(worker, "_load_daily", return_value=provider), contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(ValueError):
                        worker.fetch(self.project, "d", "000001", "2026-12-24", "2026-12-25")
                self.assertIs(provider._parse_sohu_response, original)

    def test_invalid_prices_and_timestamp_are_rejected(self):
        for row in (dict(bar(), close=float("nan")), dict(bar(), low=11.5), dict(bar(), volume=-1), dict(bar(), time="2026-12-24 09:45:00")):
            with self.subTest(row=row):
                period = "15m" if "time" in row else "d"
                with self.assertRaises(ValueError):
                    worker._validate_rows([row], period, date(2026, 12, 24), date(2026, 12, 25))

    def test_sina_fetches_once_and_filters_dates_without_losing_coverage(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()), fetch_bars=Mock(return_value=[
            bar(20261223, time="2026-12-23 09:45:00"),
            bar(20261224, time="2026-12-24 09:45:00"),
            bar(20261225, time="2026-12-25 15:00:00"),
        ]))
        original_requests = provider.requests
        with patch.object(worker, "_load_module", return_value=provider) as load:
            result = worker.fetch(self.project, "15m", "000001", "2026-12-24", "2026-12-24")
        load.assert_called_once_with("_stock_replay_sina", self.project / "fetch_kline_15m_sina.py")
        provider.fetch_bars.assert_called_once_with("000001")
        self.assertEqual(provider.SINA, worker.SINA_ENDPOINT)
        self.assertEqual(provider.DATALEN, 85)
        self.assertIs(provider.requests, original_requests)
        self.assertEqual(result["source"], "sina")
        self.assertEqual(result["volume_unit"], "share")
        self.assertEqual(result["adjust"], "unknown")
        self.assertEqual([row["day"] for row in result["data"]], [20261224])
        self.assertNotIn("amount", result["data"][0])
        self.assertEqual(result["coverage"]["returned_bars"], 3)
        self.assertEqual(result["coverage"]["available_start"], "2026-12-23 09:45:00")
        self.assertEqual(result["coverage"]["available_end"], "2026-12-25 15:00:00")
        self.assertEqual(result["coverage"]["initial_requested_bars"], 85)
        self.assertEqual(result["coverage"]["requested_bars"], 85)
        self.assertEqual(result["coverage"]["request_count"], 1)

    def test_sina_window_counts_weekdays_to_today_not_requested_end(self):
        self.assertEqual(worker.sina_window_size(date(2026, 12, 29)), 34)
        self.assertEqual(worker.sina_window_size(date(2026, 12, 25)), 68)
        self.assertEqual(worker.sina_window_size(date(2026, 12, 26)), 51)
        self.assertEqual(worker.sina_window_size(date(2026, 12, 27), date(2026, 12, 27)), 32)
        self.assertEqual(worker.sina_window_size(date(2020, 1, 1)), 8000)
        with self.assertRaises(ValueError):
            worker.sina_window_size(date(2026, 12, 30))
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()),
                                   fetch_bars=Mock(return_value=[bar(20261224, time="2026-12-24 09:45:00")]))
        result = worker._fetch_minute(provider, "000001", date(2026, 12, 24), date(2026, 12, 24))
        self.assertEqual(result["coverage"]["requested_bars"], 85)

    @staticmethod
    def minute_window(count, first_day="2026-12-28"):
        clocks = ("09:45:00", "10:00:00", "10:15:00", "10:30:00", "10:45:00", "11:00:00", "11:15:00", "11:30:00",
                  "13:15:00", "13:30:00", "13:45:00", "14:00:00", "14:15:00", "14:30:00", "14:45:00", "15:00:00")
        first = date.fromisoformat(first_day)
        rows = []
        for index in range(count):
            current = first + timedelta(days=index // 16)
            rows.append(bar(int(current.strftime("%Y%m%d")), time=current.isoformat() + " " + clocks[index % 16]))
        return rows

    def test_full_short_window_expands_until_start_morning_is_present(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()))
        requests = []

        def fetch(code):
            requests.append(provider.DATALEN)
            return self.minute_window(34) if len(requests) == 1 else self.minute_window(68, "2026-12-24")

        provider.fetch_bars = fetch
        with patch.object(worker, "sina_window_size", return_value=34):
            result = worker._fetch_minute(provider, "000001", date(2026, 12, 24), date(2026, 12, 29))
        self.assertEqual(requests, [34, 68])
        self.assertTrue(result["coverage"]["covers_start"])
        self.assertEqual(result["coverage"]["request_count"], 2)
        self.assertEqual(result["coverage"]["requested_bars"], 68)

    def test_partial_start_day_is_not_mistaken_for_full_overlap(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()))
        calls = []

        def fetch(code):
            calls.append(provider.DATALEN)
            if len(calls) == 1:
                return self.minute_window(35, "2026-12-24")[1:]
            return self.minute_window(68, "2026-12-24")

        provider.fetch_bars = fetch
        with patch.object(worker, "sina_window_size", return_value=34):
            result = worker._fetch_minute(provider, "000001", date(2026, 12, 24), date(2026, 12, 29))
        self.assertEqual(calls, [34, 68])
        self.assertTrue(result["coverage"]["covers_start"])

    def test_short_listing_or_suspended_history_does_not_expand_to_maximum(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()),
                                   fetch_bars=Mock(return_value=self.minute_window(16)))
        with patch.object(worker, "sina_window_size", return_value=34):
            result = worker._fetch_minute(provider, "000001", date(2026, 12, 24), date(2026, 12, 29))
        provider.fetch_bars.assert_called_once_with("000001")
        self.assertEqual(result["coverage"]["requested_bars"], 34)
        self.assertTrue(result["coverage"]["history_exhausted"])
        self.assertFalse(result["coverage"]["covers_start"])

    def test_expansion_is_bounded_and_unconfirmed_truncation_fails(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()))
        calls = []

        def fetch(code):
            calls.append(provider.DATALEN)
            return self.minute_window(provider.DATALEN)

        provider.fetch_bars = fetch
        with patch.object(worker, "sina_window_size", return_value=34):
            with self.assertRaisesRegex(ValueError, "无法确认"):
                worker._fetch_minute(provider, "000001", date(2026, 12, 24), date(2026, 12, 29))
        self.assertEqual(calls, [34, 68, 136])

    def test_window_expansion_never_exceeds_8000(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()))
        calls = []

        def fetch(code):
            calls.append(provider.DATALEN)
            return self.minute_window(5000, "2021-01-01")

        provider.fetch_bars = fetch
        with patch.object(worker, "sina_window_size", return_value=5000):
            result = worker._fetch_minute(provider, "000001", date(2020, 1, 1), date(2026, 12, 29))
        self.assertEqual(calls, [5000, 8000])
        self.assertEqual(result["coverage"]["requested_bars"], 8000)
        self.assertTrue(result["coverage"]["history_exhausted"])

    def test_dates_outside_sina_window_report_empty_with_limitation(self):
        provider = SimpleNamespace(requests=SimpleNamespace(get=Mock()),
                                   fetch_bars=Mock(return_value=[bar(time="2026-12-25 15:00:00")]))
        result = worker._fetch_minute(provider, "000001", date(2025, 1, 1), date(2025, 1, 31))
        self.assertEqual(result["data"], [])
        self.assertEqual(result["coverage"]["returned_bars"], 1)
        self.assertIn("无法据此补齐更早历史", result["coverage"]["message"])

    def test_sina_raw_date_only_record_is_rejected_and_requests_restored(self):
        response = Mock()
        response.json.return_value = [{"day": "2026-12-25"}]
        original_requests = SimpleNamespace(get=Mock(return_value=response))
        provider = SimpleNamespace(requests=original_requests)
        provider.fetch_bars = lambda code: provider.requests.get(worker.SINA_ENDPOINT).json()
        with self.assertRaises(ValueError):
            worker._fetch_minute(provider, "000001", date(2026, 12, 24), date(2026, 12, 25))
        self.assertIs(provider.requests, original_requests)

    def test_check_requires_sina_script_and_requests_dependency(self):
        (self.project / "fetch_kline_15m_baostock.py").write_text("raise RuntimeError('do not import')")
        checked = worker.check(self.project)
        self.assertFalse(checked["dependencies"]["15m"]["available"])
        self.assertIn("fetch_kline_15m_sina.py", checked["dependencies"]["15m"]["message"])
        (self.project / "fetch_kline_15m_sina.py").write_text("raise RuntimeError('do not import')")
        with patch.object(worker.importlib, "import_module") as dependency:
            checked = worker.check(self.project)
        dependency.assert_called_once_with("requests")
        self.assertTrue(checked["dependencies"]["15m"]["available"])
        self.assertIn("8000", checked["dependencies"]["15m"]["message"])

    def test_conflicting_duplicate_bars_are_not_silently_overwritten(self):
        with self.assertRaisesRegex(ValueError, "冲突"):
            worker._validate_rows([bar(), dict(bar(), close=10)], "d", date(2026, 12, 24), date(2026, 12, 25))

    def test_bad_input_does_not_load_external_code(self):
        with patch.object(worker, "_load_daily") as load:
            for code, start, end in (("../x", "2026-12-24", "2026-12-25"), ("000001", "20261224", "2026-12-25"), ("000001", "2026-12-26", "2026-12-25")):
                with self.assertRaises(ValueError):
                    worker.fetch(self.project, "d", code, start, end)
            load.assert_not_called()

    def test_cli_writes_valid_payload_atomically(self):
        output = self.project / "result.json"
        args = ["--project", str(self.project), "--period", "d", "--code", "000001", "--start", "2026-12-24", "--end", "2026-12-25", "--output", str(output)]
        payload = {"code": "000001", "data": [bar()]}
        with patch.object(worker, "fetch", return_value=payload), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(worker.main(args), 0)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), payload)
        self.assertFalse(output.with_name("result.json.tmp").exists())
        original = output.read_bytes()
        with patch.object(worker, "fetch", side_effect=RuntimeError("failed")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(worker.main(args), 1)
        self.assertEqual(output.read_bytes(), original)

    def request(self, request_id="first", period="d", **changes):
        return {"request_id": request_id, "period": period, "code": "000001",
                "start": "2026-12-24", "end": "2026-12-25",
                "output": str(self.project / (request_id + ".json")), **changes}

    def test_serve_jsonl_keeps_diagnostics_off_stdout_and_continues_after_error(self):
        requests = [self.request("bad"), self.request("good")]
        calls = []

        def fetch(project, period, code, start, end):
            print("provider diagnostic")
            calls.append(code)
            if len(calls) == 1:
                raise RuntimeError("simulated upstream error")
            return {"code": code, "data": [bar()]}

        incoming = io.StringIO("\n".join(json.dumps(item) for item in requests) + "\n")
        outgoing, diagnostics = io.StringIO(), io.StringIO()
        with patch.object(worker, "fetch", side_effect=fetch), contextlib.redirect_stderr(diagnostics):
            self.assertEqual(worker.serve(self.project, incoming, outgoing), 0)
        responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
        self.assertEqual(responses[0], {"request_id": "bad", "ok": False, "error": "simulated upstream error"})
        self.assertEqual(responses[1], {"request_id": "good", "ok": True})
        self.assertNotIn("provider diagnostic", outgoing.getvalue())
        self.assertEqual(diagnostics.getvalue().count("provider diagnostic"), 2)
        self.assertFalse((self.project / "bad.json").exists())
        self.assertTrue((self.project / "good.json").exists())
        self.assertIsNone(worker._RUNTIME)

    def test_serve_malformed_lines_report_errors_then_accept_valid_request(self):
        valid = self.request()
        lines = ["{", "[]", json.dumps({"request_id": "missing"}), json.dumps(dict(valid, extra=True)), json.dumps(valid)]
        outgoing = io.StringIO()
        with patch.object(worker, "fetch", return_value={"code": "000001", "data": []}) as fetch:
            worker.serve(self.project, io.StringIO("\n".join(lines)), outgoing)
        responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
        self.assertEqual([item["ok"] for item in responses], [False, False, False, False, True])
        self.assertEqual([item["request_id"] for item in responses], [None, None, "missing", "first", "first"])
        fetch.assert_called_once()

    def test_serve_atomic_save_failure_does_not_ack_success_or_stop_worker(self):
        outgoing = io.StringIO()
        first, second = self.request("first"), self.request("second")
        writer = worker._write_output

        def write(path, document):
            if Path(path).name == "first.json":
                raise OSError("disk full")
            return writer(path, document)

        with patch.object(worker, "fetch", return_value={"code": "000001", "data": []}), patch.object(worker, "_write_output", side_effect=write):
            worker.serve(self.project, io.StringIO(json.dumps(first) + "\n" + json.dumps(second)), outgoing)
        responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
        self.assertEqual(responses[0]["ok"], False)
        self.assertIn("disk full", responses[0]["error"])
        self.assertEqual(responses[1]["ok"], True)

    def test_serve_reuses_sina_module_and_session_preserves_original_parameters(self):
        raw = [{"day": "2026-12-25 09:45:00", "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100}]
        response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: raw)
        session = SimpleNamespace(get=Mock(return_value=response), close=Mock())
        original_requests = SimpleNamespace(Session=Mock(return_value=session), get=Mock())
        provider = SimpleNamespace(requests=original_requests)

        def fetch_bars(code):
            payload = provider.requests.get(provider.SINA, params={"symbol": "sz" + code, "scale": "15", "ma": "no", "datalen": str(provider.DATALEN)}, timeout=30).json()
            return [bar(int(row["day"][:10].replace("-", "")), time=row["day"]) for row in payload]

        provider.fetch_bars = fetch_bars
        outgoing = io.StringIO()
        lines = [self.request("one", "15m"), self.request("two", "15m")]
        with patch.object(worker, "_load_module", return_value=provider) as load:
            worker.serve(self.project, io.StringIO("\n".join(json.dumps(item) for item in lines)), outgoing)
        self.assertTrue(all(json.loads(line)["ok"] for line in outgoing.getvalue().splitlines()))
        load.assert_called_once_with("_stock_replay_sina", self.project / "fetch_kline_15m_sina.py")
        original_requests.Session.assert_called_once()
        original_requests.get.assert_not_called()
        self.assertEqual(session.get.call_count, 2)
        for call in session.get.call_args_list:
            self.assertEqual(call.args[0], worker.SINA_ENDPOINT)
            self.assertEqual(call.kwargs["params"], {"symbol": "sz000001", "scale": "15", "ma": "no", "datalen": "85"})
        session.close.assert_called_once()
        self.assertIs(provider.requests, original_requests)

    def test_serve_reuses_daily_module_but_restores_parser_between_requests(self):
        provider = daily_provider([{"code": "cn_000001", "status": 0, "hq": [bar()]}])
        original_parser = provider._parse_sohu_response
        outgoing = io.StringIO()
        lines = [self.request("one"), self.request("two")]
        with patch.object(worker, "_load_daily", return_value=provider) as load:
            worker.serve(self.project, io.StringIO("\n".join(json.dumps(item) for item in lines)), outgoing)
        load.assert_called_once_with(self.project)
        self.assertEqual(provider.get_kline_data.call_count, 2)
        self.assertIs(provider._parse_sohu_response, original_parser)
        self.assertTrue(all(json.loads(line)["ok"] for line in outgoing.getvalue().splitlines()))

    def test_serve_daily_reuses_session_and_preserves_url_headers_timeout_without_global_patch(self):
        provider = http_daily_provider()
        original_urllib, original_urlopen = provider.urllib, urllib.request.urlopen
        response = SimpleNamespace(status_code=200, reason="OK", headers={},
                                   content=json.dumps([{"status": 0, "code": "cn_000001", "hq": [bar()]}]).encode(),
                                   close=Mock())
        session = SimpleNamespace(get=Mock(return_value=response), close=Mock())
        requests = SimpleNamespace(Session=Mock(return_value=session), exceptions=SimpleNamespace(RequestException=OSError))
        outgoing = io.StringIO()
        lines = [self.request("one"), self.request("two")]

        def verify_transport(*args, **kwargs):
            self.assertIs(urllib.request.urlopen, original_urlopen)
            self.assertIsNot(provider.urllib, original_urllib)
            return response

        session.get.side_effect = verify_transport
        with patch.object(worker, "_load_daily", return_value=provider) as load, patch.object(worker.importlib, "import_module", return_value=requests):
            worker.serve(self.project, io.StringIO("\n".join(json.dumps(item) for item in lines)), outgoing)
        self.assertTrue(all(json.loads(line)["ok"] for line in outgoing.getvalue().splitlines()))
        load.assert_called_once_with(self.project)
        requests.Session.assert_called_once()
        self.assertEqual(session.get.call_count, 2)
        for call in session.get.call_args_list:
            self.assertEqual(call.args[0], "https://q.stock.sohu.com/hisHq?code=cn_000001&start=20261224&end=20261225&period=d")
            self.assertEqual({key.lower(): value for key, value in call.kwargs["headers"].items()},
                             {"user-agent": "provider-agent", "x-test": "preserved"})
            self.assertEqual(call.kwargs["timeout"], 20)
            self.assertNotIn("verify", call.kwargs)
            self.assertNotIn("proxies", call.kwargs)
        self.assertEqual(response.close.call_count, 2)
        session.close.assert_called_once()
        self.assertIs(provider.urllib, original_urllib)
        self.assertIs(urllib.request.urlopen, original_urlopen)
        self.assertEqual(json.loads((self.project / "one.json").read_text(encoding="utf-8"))["name"], "原数据模型")

    def test_serve_daily_http_and_network_failures_stay_failures_then_worker_recovers(self):
        class RequestFailure(Exception):
            pass

        provider = http_daily_provider()
        original_urllib, original_parser = provider.urllib, provider._parse_sohu_response
        denied = SimpleNamespace(status_code=503, reason="Service Unavailable", headers={}, content=b"", close=Mock())
        good = SimpleNamespace(status_code=200, reason="OK", headers={},
                               content=json.dumps([{"status": 0, "code": "cn_000001", "hq": [bar()]}]).encode(),
                               close=Mock())
        session = SimpleNamespace(get=Mock(side_effect=[denied, denied, denied,
                                  RequestFailure("connection timeout"), RequestFailure("connection timeout"),
                                  RequestFailure("connection timeout"), good]), close=Mock())
        requests = SimpleNamespace(Session=Mock(return_value=session), exceptions=SimpleNamespace(RequestException=RequestFailure))
        outgoing, diagnostics = io.StringIO(), io.StringIO()
        lines = [self.request("denied"), self.request("timeout"), self.request("good")]
        with patch.object(worker, "_load_daily", return_value=provider), patch.object(worker.importlib, "import_module", return_value=requests), contextlib.redirect_stderr(diagnostics):
            worker.serve(self.project, io.StringIO("\n".join(json.dumps(item) for item in lines)), outgoing)
        replies = [json.loads(line) for line in outgoing.getvalue().splitlines()]
        self.assertEqual([reply["ok"] for reply in replies], [False, False, True])
        self.assertIn("503", replies[0]["error"])
        self.assertIn("connection timeout", replies[1]["error"])
        self.assertIn("HTTP错误", diagnostics.getvalue())
        self.assertIn("网络错误", diagnostics.getvalue())
        self.assertFalse((self.project / "denied.json").exists())
        self.assertFalse((self.project / "timeout.json").exists())
        self.assertTrue((self.project / "good.json").exists())
        self.assertEqual(denied.close.call_count, 3)
        good.close.assert_called_once()
        session.close.assert_called_once()
        self.assertEqual(session.get.call_count, 7)
        self.assertEqual(sum(call.args[0] == 1 for call in self.sleep.call_args_list), 2)
        self.assertEqual(sum(call.args[0] == 2 for call in self.sleep.call_args_list), 2)
        self.assertIs(provider.urllib, original_urllib)
        self.assertIs(provider._parse_sohu_response, original_parser)

    def test_daily_rate_limit_separates_successful_gets_by_04_seconds(self):
        provider = http_daily_provider()
        response = SimpleNamespace(status_code=200, reason="OK", headers={},
                                   content=json.dumps([{"status": 0, "code": "cn_000001", "hq": []}]).encode(),
                                   close=Mock())
        starts = []

        def get(*args, **kwargs):
            starts.append(self.clock)
            return response

        session = SimpleNamespace(get=Mock(side_effect=get), close=Mock())
        requests = SimpleNamespace(Session=Mock(return_value=session), exceptions=SimpleNamespace(RequestException=OSError))
        lines = [self.request("one"), self.request("two"), self.request("three")]
        outgoing = io.StringIO()
        with patch.object(worker, "_load_daily", return_value=provider), patch.object(worker.importlib, "import_module", return_value=requests):
            worker.serve(self.project, io.StringIO("\n".join(json.dumps(item) for item in lines)), outgoing)
        self.assertEqual(starts, [0.0, 0.4, 0.8])
        self.assertTrue(all(json.loads(line)["ok"] for line in outgoing.getvalue().splitlines()))

    def test_daily_transient_http_retry_respects_capped_retry_after_then_falls_back(self):
        class RequestFailure(Exception):
            pass

        provider = http_daily_provider()
        first = SimpleNamespace(status_code=429, reason="Too Many Requests", headers={"Retry-After": "30"}, content=b"", close=Mock())
        second = SimpleNamespace(status_code=503, reason="Unavailable", headers={"Retry-After": "not-an-integer"}, content=b"", close=Mock())
        good = SimpleNamespace(status_code=200, reason="OK", headers={},
                               content=json.dumps([{"status": 0, "code": "cn_000001", "hq": []}]).encode(), close=Mock())
        session = SimpleNamespace(get=Mock(side_effect=[first, second, good]), close=Mock())
        requests = SimpleNamespace(Session=Mock(return_value=session), exceptions=SimpleNamespace(RequestException=RequestFailure))
        outgoing = io.StringIO()
        with patch.object(worker, "_load_daily", return_value=provider), patch.object(worker.importlib, "import_module", return_value=requests):
            worker.serve(self.project, io.StringIO(json.dumps(self.request())), outgoing)
        self.assertTrue(json.loads(outgoing.getvalue())["ok"])
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [10, 2])
        for response in (first, second, good):
            response.close.assert_called_once()

    def test_daily_parse_error_and_other_http_status_are_not_retried(self):
        class RequestFailure(Exception):
            pass

        for response in (
            SimpleNamespace(status_code=500, reason="Internal Error", headers={}, content=b"", close=Mock()),
            SimpleNamespace(status_code=200, reason="OK", headers={}, content=b"not-json", close=Mock()),
        ):
            with self.subTest(status=response.status_code):
                provider = http_daily_provider()
                session = SimpleNamespace(get=Mock(return_value=response), close=Mock())
                requests = SimpleNamespace(Session=Mock(return_value=session), exceptions=SimpleNamespace(RequestException=RequestFailure))
                outgoing = io.StringIO()
                with patch.object(worker, "_load_daily", return_value=provider), patch.object(worker.importlib, "import_module", return_value=requests), contextlib.redirect_stderr(io.StringIO()):
                    worker.serve(self.project, io.StringIO(json.dumps(self.request())), outgoing)
                self.assertFalse(json.loads(outgoing.getvalue())["ok"])
                session.get.assert_called_once()
                response.close.assert_called_once()

    def test_single_daily_fetch_keeps_original_urllib_transport(self):
        provider = http_daily_provider()
        raw = json.dumps([{"status": 0, "code": "cn_000001", "hq": [bar()]}]).encode()
        with patch.object(worker, "_load_daily", return_value=provider), patch.object(urllib.request, "urlopen", return_value=io.BytesIO(raw)) as urlopen, patch.object(worker.importlib, "import_module") as imported:
            result = worker.fetch(self.project, "d", "000001", "2026-12-24", "2026-12-25")
        self.assertEqual(len(result["data"]), 1)
        urlopen.assert_called_once()
        imported.assert_not_called()
        self.assertIs(provider.urllib, urllib)

    def test_serve_cli_real_subprocess_protocol_and_module_cache_without_network(self):
        api = self.project / "api"
        api.mkdir()
        (api / "models.py").write_text("", encoding="utf-8")
        (api / "sohu_api.py").write_text(
            "import json\n"
            "from types import SimpleNamespace\n"
            "print('legacy import diagnostic')\n"
            "calls = 0\n"
            "def _parse_sohu_response(raw):\n"
            "    return json.loads(raw)[0]['hq']\n"
            "def get_kline_data(code, start, end, period):\n"
            "    global calls\n"
            "    calls += 1\n"
            "    print('legacy fetch diagnostic')\n"
            "    rows = _parse_sohu_response(json.dumps([{'status': 0, 'code': 'cn_' + code, 'hq': []}]))\n"
            "    return SimpleNamespace(to_dict=lambda: {'code': code, 'name': str(calls), 'data': rows})\n",
            encoding="utf-8",
        )
        lines = ["{", json.dumps(self.request("one")), json.dumps(self.request("two"))]
        result = subprocess.run(
            [sys.executable, "-B", "-m", "app.kline_provider", "--project", str(self.project), "--serve"],
            input="\n".join(lines) + "\n", text=True, encoding="utf-8", capture_output=True,
            cwd=str(Path(__file__).resolve().parents[1]), timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([item["ok"] for item in responses], [False, True, True])
        self.assertEqual(json.loads((self.project / "one.json").read_text(encoding="utf-8"))["name"], "1")
        self.assertEqual(json.loads((self.project / "two.json").read_text(encoding="utf-8"))["name"], "2")
        self.assertEqual(result.stderr.count("legacy import diagnostic"), 1)
        self.assertEqual(result.stderr.count("legacy fetch diagnostic"), 2)
        self.assertFalse((api / "__pycache__").exists())


if __name__ == "__main__":
    unittest.main()
