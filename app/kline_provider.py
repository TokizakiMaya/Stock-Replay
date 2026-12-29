"""Isolated adapter for the user's existing stock_tool fetch functions.

This worker only fetches. The web service owns merging and saving market files.
Run with ``python -m app.kline_provider --help`` for the subprocess contract.
"""

import argparse
import contextlib
import importlib
import importlib.util
import io
import json
import math
import os
import re
import sys
import time
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.error import HTTPError, URLError

SINA_ENDPOINT = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
SINA_DATALEN = 8000
SINA_MAX_WINDOW_REQUESTS = 3
SOHU_MIN_INTERVAL = 0.4
SOHU_MAX_ATTEMPTS = 3
_RUNTIME = None


class _WorkerRuntime:
    """Module/session reuse is limited to one serial JSONL worker."""

    def __init__(self):
        self.modules = {}
        self.sessions = {}
        self.last_daily_start = None

    def provider(self, project, period):
        key = (str(project), period)
        if key not in self.modules:
            self.modules[key] = (_load_daily(project) if period == "d" else
                                 _load_module("_stock_replay_sina", project / "fetch_kline_15m_sina.py"))
        return self.modules[key]

    def minute_session(self, provider):
        key = ("15m", id(provider))
        if key not in self.sessions:
            self.sessions[key] = provider.requests.Session()
        return self.sessions[key]

    def daily_session(self, provider):
        key = ("d", id(provider))
        if key not in self.sessions:
            requests = importlib.import_module("requests")
            self.sessions[key] = requests.Session()
        return self.sessions[key]

    def wait_daily_slot(self):
        if self.last_daily_start is not None:
            remaining = self.last_daily_start + SOHU_MIN_INTERVAL - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        self.last_daily_start = time.monotonic()

    def close(self):
        for session in self.sessions.values():
            try:
                session.close()
            except Exception:
                pass
        self.sessions.clear()
        self.modules.clear()


def china_today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def _sohu_retry_delay(headers, attempt):
    retry_after = str(headers.get("Retry-After", "")).strip()
    if re.fullmatch(r"[0-9]+", retry_after):
        return min(10, int(retry_after))
    return attempt + 1


def sina_window_size(start, today=None):
    """Count the rolling-window distance to *today*, not the requested end.

    Weekdays deliberately overestimate trading days during holidays. Seventeen
    bars include a possible auction bar; one additional day's buffer preserves
    the overlap day's opening slots near a window boundary.
    """
    today = china_today() if today is None else today
    if start > today:
        raise ValueError("开始日期不能晚于上海今天")
    days = (today - start).days + 1
    weeks, remainder = divmod(days, 7)
    weekdays = weeks * 5 + sum((start.weekday() + offset) % 7 < 5 for offset in range(remainder))
    return max(32, min(SINA_DATALEN, weekdays * 17 + 17))


def _load_module(name: str, path: Path):
    if not path.is_file():
        raise ValueError("K 线 API 项目缺少文件：" + str(path))
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError("无法加载 K 线 API 模块：" + str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _load_daily(project: Path):
    # Import only models + sohu_api, avoiding api/__init__.py and its unrelated
    # financial-report/PDF dependencies. This namespace lives in the worker.
    package_name = "_stock_replay_kline_api"
    package = types.ModuleType(package_name)
    package.__path__ = [str(project / "api")]
    package.__package__ = package_name
    sys.modules[package_name] = package
    _load_module(package_name + ".models", project / "api" / "models.py")
    return _load_module(package_name + ".sohu_api", project / "api" / "sohu_api.py")


def _parse_date(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("日期请使用 YYYY-MM-DD 格式")
    return parsed


def _validate_rows(rows: Any, period: str, start: date, end: date) -> List[Dict[str, Any]]:
    if not isinstance(rows, list):
        raise ValueError("上游 K 线格式无效")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("上游 K 线格式无效")
        day_text = str(row.get("day", ""))
        if not re.fullmatch(r"[0-9]{8}", day_text):
            raise ValueError("上游 K 线日期无效")
        row_date = datetime.strptime(day_text, "%Y%m%d").date()
        if not start <= row_date <= end:
            continue
        key = day_text
        if period == "15m":
            stamp = row.get("time")
            if not isinstance(stamp, str):
                raise ValueError("上游 15 分钟 K 线缺少时间")
            parsed_stamp = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
            if parsed_stamp.strftime("%Y-%m-%d %H:%M:%S") != stamp or parsed_stamp.date() != row_date:
                raise ValueError("上游 15 分钟 K 线时间与日期不一致")
            if parsed_stamp.second or (parsed_stamp.minute % 15 and (parsed_stamp.hour, parsed_stamp.minute) != (9, 25)):
                raise ValueError("上游时间不在 15 分钟边界")
            key = stamp
        values = {}
        for field in ("open", "high", "low", "close", "volume"):
            value = row.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("上游 K 线数值无效：" + field)
            if value < 0 or (field != "volume" and value == 0):
                raise ValueError("上游 K 线价格须为正数、成交量不能为负数：" + field)
            values[field] = value
        if values["low"] > min(values["open"], values["close"]) or values["high"] < max(values["open"], values["close"]):
            raise ValueError("上游 K 线最高价/最低价无效")
        # Preserve provider fields and units; JSON encoding below also rejects
        # non-finite numbers in optional columns.
        normalized = dict(row, day=int(day_text))
        if key in result and result[key] != normalized:
            raise ValueError("上游同一时点存在冲突 K 线")
        result[key] = normalized
    return [result[key] for key in sorted(result, reverse=True)]


def _fetch_daily(provider, code: str, start: str, end: str) -> Dict[str, Any]:
    # The legacy public function catches request/parse errors and returns the
    # same empty object as a successful holiday response. Validate its parser
    # input and capture its diagnostics so failures cannot masquerade as empty.
    parser = provider._parse_sohu_response
    parse_errors = []
    original_urllib = getattr(provider, "urllib", None)
    if _RUNTIME is not None and original_urllib is not None:
        requests = importlib.import_module("requests")
        runtime = _RUNTIME
        session = runtime.daily_session(provider)

        def pooled_urlopen(request, timeout=20):
            url = request if isinstance(request, str) else request.full_url
            headers = {} if isinstance(request, str) else dict(request.header_items())
            if not isinstance(request, str) and request.get_method() != "GET":
                raise URLError("K 线传输适配仅支持 GET")
            for attempt in range(SOHU_MAX_ATTEMPTS):
                runtime.wait_daily_slot()
                response = None
                retry_delay = None
                try:
                    # Preserve TLS verification and normal proxy discovery.
                    # Only transient transport failures are retried; parsing
                    # stays entirely in the original API/parser below.
                    response = session.get(url, headers=headers, timeout=timeout)
                    if response.status_code in (429, 503) and attempt + 1 < SOHU_MAX_ATTEMPTS:
                        retry_delay = _sohu_retry_delay(response.headers, attempt)
                    elif response.status_code >= 400:
                        raise HTTPError(url, response.status_code, response.reason, response.headers, None)
                    else:
                        return io.BytesIO(response.content)
                except requests.exceptions.RequestException as exc:
                    if attempt + 1 >= SOHU_MAX_ATTEMPTS:
                        raise URLError(str(exc)) from exc
                    retry_delay = attempt + 1
                finally:
                    if response is not None:
                        response.close()
                # The response is closed before sleeping, returning its
                # connection to the pool. At most two backoffs are possible.
                time.sleep(retry_delay)

        # Replace this provider's namespace reference, never mutate the shared
        # urllib.request module (requests itself can use urllib proxy helpers).
        provider.urllib = types.SimpleNamespace(
            parse=original_urllib.parse,
            request=types.SimpleNamespace(Request=original_urllib.request.Request, urlopen=pooled_urlopen),
        )

    def strict_parser(raw):
        try:
            response = json.loads(raw)
            if not isinstance(response, list):
                raise ValueError("日 K 接口返回格式无效")
            if not response:
                return []
            item = response[0]
            if not isinstance(item, dict) or item.get("status") != 0:
                raise ValueError("日 K 接口返回错误状态")
            if item.get("code") and item["code"] != "cn_" + code:
                raise ValueError("日 K 接口响应股票代码不一致")
            rows = item.get("hq")
            if not isinstance(rows, list):
                raise ValueError("日 K 接口缺少有效 hq 数据")
            parsed = parser(raw)
            if len(parsed) != len(rows):
                raise ValueError("日 K 接口包含无法解析的 K 线")
            return parsed
        except Exception as exc:
            parse_errors.append(str(exc))
            raise

    provider._parse_sohu_response = strict_parser
    diagnostics = io.StringIO()
    try:
        with contextlib.redirect_stdout(diagnostics):
            stock = provider.get_kline_data(code, start.replace("-", ""), end.replace("-", ""), period="d")
    finally:
        provider._parse_sohu_response = parser
        if original_urllib is not None:
            provider.urllib = original_urllib
        message = diagnostics.getvalue()
        if message:
            print(message, end="", flush=True)
    if parse_errors:
        raise ValueError(parse_errors[0])
    if any(marker in message for marker in ("HTTP错误", "网络错误", "获取数据失败", "解析API响应失败", "创建KlineRecord失败", "解析行数据失败")):
        raise RuntimeError("日 K 上游请求或解析失败：" + message.strip())
    if stock is None:
        raise ValueError("日 K 接口未返回数据对象")
    payload = stock.to_dict()
    if str(payload.get("code")) != code:
        raise ValueError("日 K 接口返回的股票代码不一致")
    return payload


def _fetch_minute(provider, code, start, end):
    # Sina returns a rolling window, NOT a date-paginated history. Estimate its
    # size to today, verify the boundary, and only then filter locally.
    provider.SINA = SINA_ENDPOINT
    initial_requested = sina_window_size(start)
    requested = initial_requested
    request_count = 0
    original_requests = provider.requests
    transport = _RUNTIME.minute_session(provider) if _RUNTIME is not None else original_requests

    def checked_get(*args, **kwargs):
        response = transport.get(*args, **kwargs)
        response.raise_for_status()
        payload = response.json()
        if payload is not None:
            if not isinstance(payload, list):
                raise ValueError("新浪分钟接口返回格式无效")
            for item in payload:
                if not isinstance(item, dict):
                    raise ValueError("新浪分钟接口包含非法记录")
                stamp = item.get("day")
                if not isinstance(stamp, str):
                    raise ValueError("新浪分钟接口缺少完整时间")
                parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
                if parsed.strftime("%Y-%m-%d %H:%M:%S") != stamp:
                    raise ValueError("新浪分钟接口时间格式无效")
        return types.SimpleNamespace(raise_for_status=response.raise_for_status, json=lambda: payload)

    # The legacy parser silently skips short timestamps. Validate the raw JSON
    # first so a malformed response cannot become a successful partial update.
    provider.requests = types.SimpleNamespace(get=checked_get)
    try:
        while True:
            provider.DATALEN = requested
            request_count += 1
            rows = _validate_rows(provider.fetch_bars(code), "15m", date.min, date.max)
            earliest = rows[-1]["time"] if rows else None
            covers_start = bool(earliest and earliest <= start.isoformat() + " 09:45:00")
            # A short response is the available history, including newly listed
            # and suspended stocks. Expanding it cannot manufacture older bars.
            exhausted = len(rows) < requested
            if covers_start or exhausted or not rows:
                break
            if requested >= SINA_DATALEN or request_count >= SINA_MAX_WINDOW_REQUESTS:
                raise ValueError("新浪窗口扩容后仍未覆盖开始日期的完整交易时段，无法确认增量完整性")
            requested = min(SINA_DATALEN, requested * 2)
    finally:
        provider.requests = original_requests
    selected = _validate_rows(rows, "15m", start, end)
    earliest, latest = (rows[-1]["time"], rows[0]["time"]) if rows else (None, None)
    message = ("新浪本次返回 {} 根（{} 至 {}），所选日期内 {} 根。".format(
        len(rows), earliest, latest, len(selected)) if rows else "新浪本次未返回 K 线，已有数据保留。")
    if earliest and start.isoformat() < earliest[:10]:
        message += "所选开始日期早于接口返回窗口，无法据此补齐更早历史。"
    if latest and end.isoformat() > latest[:10]:
        message += "所选结束日期晚于最新返回日期，请以实际记录为准。"
    return {"code": code, "name": "", "period": "15m", "source": "sina",
            "adjust": "unknown", "volume_unit": "share", "amount_unit": "yuan",
            "coverage": {"mode": "latest_window", "requested_bars": requested,
                         "initial_requested_bars": initial_requested, "request_count": request_count,
                         "covers_start": covers_start, "history_exhausted": exhausted,
                         "returned_bars": len(rows), "available_start": earliest,
                         "available_end": latest, "message": message},
            "data": selected}


def fetch(project: Path, period: str, code: str, start: str, end: str) -> Dict[str, Any]:
    """Fetch one stock using the existing project without saving to its data dirs."""
    # External project imports must not write even __pycache__ to source paths.
    sys.dont_write_bytecode = True
    project = Path(project).resolve()
    if not project.is_dir():
        raise ValueError("K 线 API 项目目录不存在：" + str(project))
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("股票代码必须是 6 位数字")
    if period not in ("d", "15m"):
        raise ValueError("仅支持日 K 和 15 分钟 K 线")
    start_date, end_date = _parse_date(start), _parse_date(end)
    if start_date > end_date:
        raise ValueError("开始日期不能晚于结束日期")

    if period == "d":
        provider = _RUNTIME.provider(project, period) if _RUNTIME is not None else _load_daily(project)
        payload = _fetch_daily(provider, code, start, end)
        payload.update(period="d", source="sohu", adjust="unknown", volume_unit="hand", amount_unit="wan_yuan")
    else:
        provider = (_RUNTIME.provider(project, period) if _RUNTIME is not None else
                    _load_module("_stock_replay_sina", project / "fetch_kline_15m_sina.py"))
        payload = _fetch_minute(provider, code, start_date, end_date)
    payload["data"] = _validate_rows(payload.get("data"), period, start_date, end_date)
    return payload


def check(project: Path) -> Dict[str, Any]:
    """Report local provider files/dependencies without making network requests."""
    sys.dont_write_bytecode = True
    project = Path(project).resolve()
    dependencies = {}
    for period, required, files in (
        ("d", ("pandas", "requests"), (project / "api" / "models.py", project / "api" / "sohu_api.py")),
        ("15m", ("requests",), (project / "fetch_kline_15m_sina.py",)),
    ):
        missing = [str(path) for path in files if not path.is_file()]
        if missing:
            dependencies[period] = {"available": False, "message": "API 项目缺少文件：" + "、".join(missing)}
            continue
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                for dependency in required:
                    importlib.import_module(dependency)
        except Exception as exc:
            dependencies[period] = {"available": False, "message": "当前 Python 环境无法加载 {}：{}".format(dependency, exc)}
        else:
            message = "搜狐日 K 已就绪" if period == "d" else "新浪 15 分钟已就绪：按缺口至上海今天动态估算 32–8000 根；边界不足时有界扩容，日期在本地筛选。"
            dependencies[period] = {"available": True, "message": message}
    return {"project_available": project.is_dir(), "dependencies": dependencies}


def _write_output(output, payload):
    """Never acknowledge success until the complete output has been replaced."""
    output = Path(output)
    temporary = output.with_name(output.name + ".tmp")
    try:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        output.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(output))
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _error_message(exc):
    if isinstance(exc, ModuleNotFoundError):
        return "当前 Python 环境缺少依赖 {}。搜狐日 K 需要 pandas，持久工作进程及新浪 15 分钟需要 requests。".format(exc.name or "未知模块")
    return str(exc) or type(exc).__name__


def serve(project, input_stream=None, output_stream=None):
    """Process JSONL requests serially until EOF; stdout is protocol only."""
    global _RUNTIME
    input_stream = sys.stdin if input_stream is None else input_stream
    output_stream = sys.stdout if output_stream is None else output_stream
    previous_runtime = _RUNTIME
    runtime = _WorkerRuntime()
    _RUNTIME = runtime
    try:
        for line in input_stream:
            if not line.strip():
                continue
            request_id = None
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("请求必须是 JSON 对象")
                if isinstance(request.get("request_id"), str):
                    request_id = request["request_id"]
                if request_id is None or not 1 <= len(request_id) <= 128:
                    raise ValueError("request_id 必须是 1–128 字符的字符串")
                fields = ("period", "code", "start", "end", "output")
                if any(not isinstance(request.get(field), str) or not request[field] for field in fields):
                    raise ValueError("period、code、start、end、output 必须是非空字符串")
                if set(request) - {"request_id", *fields}:
                    raise ValueError("请求包含未知字段")
                # Legacy providers print diagnostics and may configure streams
                # during import. Route all of that away from protocol stdout.
                with contextlib.redirect_stdout(sys.stderr):
                    payload = fetch(project, request["period"], request["code"], request["start"], request["end"])
                    _write_output(request["output"], payload)
                response = {"request_id": request_id, "ok": True}
            except Exception as exc:
                response = {"request_id": request_id, "ok": False, "error": _error_message(exc)}
            output_stream.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
            output_stream.flush()
    finally:
        with contextlib.redirect_stdout(sys.stderr):
            runtime.close()
        _RUNTIME = previous_runtime
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="通过现有 stock_tool 项目拉取单只股票 K 线")
    parser.add_argument("--project", required=True, type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="仅检查项目文件及 Python 依赖")
    modes.add_argument("--serve", action="store_true", help="串行处理 stdin JSONL 请求，复用模块与 HTTP 连接")
    parser.add_argument("--period", choices=("d", "15m"))
    parser.add_argument("--code")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if args.check:
        print(json.dumps(check(args.project), ensure_ascii=False), flush=True)
        return 0
    if args.serve:
        return serve(args.project)
    for name in ("period", "code", "start", "end", "output"):
        if getattr(args, name) is None:
            parser.error("拉取时必须指定 --" + name)
    try:
        payload = fetch(args.project, args.period, args.code, args.start, args.end)
        _write_output(args.output, payload)
        print("FETCH_OK code={} period={} bars={}".format(args.code, args.period, len(payload["data"])), flush=True)
        return 0
    except Exception as exc:
        print("拉取失败：" + _error_message(exc), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
