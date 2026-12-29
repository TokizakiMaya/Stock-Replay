"""Local HTTP API. File reading and numerical work run in FastAPI's worker pool."""

import logging
import platform
import threading
import time
from contextlib import asynccontextmanager
from datetime import date as calendar_date
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import Settings, load_settings
from .data import Repository
from .indicators import daily_indicators
from .replay import ReplaySession
from .paper import PaperConflict, PaperStore
from .navigation import PaperNavigator
from .signal_navigation import SignalNavigator
from .screener import MacdScreenService
from .kline_update import KlineUpdateService, UpdateConflict

STATIC_DIR = Path(__file__).parent / "static"
ANALYSIS01_REPORT = Path(__file__).resolve().parent.parent / "artifacts" / "analysis01" / "full" / "report.html"
LOG = logging.getLogger(__name__)


class KlineUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    period: Literal["d", "15m"]
    scope: Literal["selected", "all"] = "selected"
    codes: List[str] = Field(default_factory=list, max_length=10000)
    start: str
    end: str


class KlineSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["selected", "all"] = "all"
    codes: List[str] = Field(default_factory=list, max_length=10000)


class ReplayRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")
    date: str

    @field_validator("date")
    @classmethod
    def valid_date(cls, value: str) -> str:
        parsed = calendar_date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("日期请使用 YYYY-MM-DD 格式")
        return value


class ControlRequest(BaseModel):
    action: Literal["play", "pause", "reset", "step", "seek", "progress", "end", "speed"]
    value: Any = None


class PaperCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(pattern=r"^[0-9]{6}$")
    start_time: Optional[str] = None
    start_date: Optional[str] = None
    initial_cash: Decimal = Field(default=Decimal("100000"), ge=1000, le=1000000000,
                                  decimal_places=2, allow_inf_nan=False)
    t_plus_one: StrictBool = True
    request_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,80}$")

    @field_validator("start_time")
    @classmethod
    def valid_start_time(cls, value):
        if value is not None:
            parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            if parsed.strftime("%Y-%m-%d %H:%M:%S") != value:
                raise ValueError("起始时点请使用 YYYY-MM-DD HH:MM:SS")
        return value

    @field_validator("start_date")
    @classmethod
    def valid_start_date(cls, value):
        if value is not None:
            parsed = calendar_date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError("起始日期请使用 YYYY-MM-DD")
        return value


class PaperMutationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0, le=1000000000, strict=True)
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,80}$")


class PaperOrderRequest(PaperMutationRequest):
    side: Literal["buy", "sell"]
    quantity: int = Field(ge=100, le=100000000, multiple_of=100, strict=True)


class PaperAdvanceRequest(PaperMutationRequest):
    action: Literal["step", "next_day"] = "step"
    steps: int = Field(default=1, ge=1, le=16, strict=True)


class PaperSwitchRequest(PaperMutationRequest):
    direction: Optional[Literal["previous", "next"]] = None
    code: Optional[str] = Field(default=None, pattern=r"^[0-9]{6}$")
    codes: Optional[List[str]] = Field(default=None, min_length=1, max_length=10000)

    @field_validator("codes")
    @classmethod
    def valid_codes(cls, values):
        if values is not None:
            from .data import validate_code
            for value in values:
                validate_code(value)
            if len(set(values)) != len(values):
                raise ValueError("筛选股票列表不能包含重复代码")
        return values

    @model_validator(mode="after")
    def one_target(self):
        if (self.direction is None) == (self.code is None):
            raise ValueError("请指定切股方向或目标股票，不能同时指定")
        if self.codes is not None and self.direction is None:
            raise ValueError("筛选股票列表须与切股方向一起使用")
        return self


class PaperScreenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    period: Literal["d"] = "d"
    lookback: int = Field(default=1, ge=1, le=20, strict=True)


class PaperSignalRequest(PaperMutationRequest):
    job_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    signal_id: Optional[str] = Field(default=None, pattern=r"^[0-9]{6}_d_[0-9]{8}$")
    direction: Optional[Literal["previous", "next"]] = None
    current_signal_id: Optional[str] = Field(default=None, pattern=r"^[0-9]{6}_d_[0-9]{8}$")

    @model_validator(mode="after")
    def one_signal_target(self):
        if (self.signal_id is None) == (self.direction is None):
            raise ValueError("请选择信号点或信号导航方向")
        if self.signal_id is not None and self.current_signal_id is not None:
            raise ValueError("直接选择信号点时不接受导航游标")
        return self


class Sessions:
    """Bound memory use and expire idle browser sessions after 30 minutes."""

    def __init__(self) -> None:
        self.items: Dict[str, ReplaySession] = {}
        self.lock = threading.RLock()

    def _prune(self) -> None:
        cutoff = time.monotonic() - 1800
        for key, session in list(self.items.items()):
            if session.last_access < cutoff:
                del self.items[key]

    def add(self, session: ReplaySession) -> None:
        with self.lock:
            self._prune()
            if len(self.items) >= 32:
                raise HTTPException(429, "回放窗口过多，请关闭不用的回放后重试")
            self.items[session.id] = session

    def get(self, key: str) -> ReplaySession:
        with self.lock:
            self._prune()
            session = self.items.get(key)
            if session is None:
                raise HTTPException(404, "回放会话已结束或过期，请重新载入该日期")
            return session

    def remove(self, key: str) -> None:
        with self.lock:
            self.items.pop(key, None)


def create_app(settings: Optional[Settings] = None, repository=None) -> FastAPI:
    settings = settings or load_settings()
    repo = repository or Repository(settings)
    sessions = Sessions()
    # A separate repository instance keeps a whole-market scan from holding
    # the foreground charts' data lock or evicting their small LRU caches.
    screen_service = MacdScreenService(Repository(settings) if repository is None else repo)
    update_service = KlineUpdateService(settings, repo)

    @asynccontextmanager
    async def lifespan(application):
        yield
        screen_service.close()
        update_service.close()

    app = FastAPI(title="Stock Replay", version="1.0.0", docs_url="/api/docs", redoc_url=None,
                  lifespan=lifespan)
    app.state.repository = repo
    app.state.sessions = sessions
    app.state.settings = settings
    app.state.paper_store = None
    app.state.screen_service = screen_service
    app.state.update_service = update_service
    paper_lock = threading.Lock()

    def paper_store():
        # Opening ordinary charts must not create or change a practice ledger.
        with paper_lock:
            if app.state.paper_store is None:
                app.state.paper_store = PaperStore(repo, settings.paper_db)
            return app.state.paper_store
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver", settings.host])

    @app.middleware("http")
    async def local_browser_requests(request: Request, call_next):
        # Same-origin JSON requests only. No CORS exposure of local stock files.
        origin = request.headers.get("origin")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin:
            if origin.rstrip("/") != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail": "仅接受本网页发出的操作"}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(FileNotFoundError)
    async def missing_file(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(ValueError)
    async def invalid_data(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(PaperConflict)
    @app.exception_handler(UpdateConflict)
    async def paper_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse({"detail": "请求格式不正确，请检查六位股票代码、日期或操作参数"}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        LOG.error("Request failed: %s", request.url.path, exc_info=exc)
        return JSONResponse({"detail": "数据读取或计算失败，请查看运行终端中的详细错误"}, status_code=500)

    @app.get("/api/status")
    def status():
        available = [directory for directory in settings.all_history_dirs if directory.is_dir()]
        available_15m = [directory for directory in settings.all_history_15m_dirs if directory.is_dir()]
        warnings = []
        if any(not directory.is_dir() for directory in settings.history_dirs):
            warnings.append("部分日 K 目录不存在，请检查 config.json")
        if not settings.tick_root.is_dir():
            warnings.append("成交数据目录不存在，请检查 config.json")
        return {"history_available": bool(available), "history_15m_available": bool(available_15m),
                "tick_available": settings.tick_root.is_dir(),
                "python": platform.python_version(), "warnings": warnings}

    @app.get("/api/stocks")
    def stocks(q: str = Query(default="", max_length=100), limit: int = Query(default=50, ge=1, le=200)):
        return {"stocks": repo.stocks(q, limit)}

    def with_indicators(result, start, end):
        for value in (start, end):
            if value is not None:
                if calendar_date.fromisoformat(value).isoformat() != value:
                    raise ValueError("日期请使用 YYYY-MM-DD 格式")
        if start and end and start > end:
            raise ValueError("开始日期不能晚于结束日期")
        result = dict(result)
        indicators = daily_indicators(result["rows"])
        indices = [i for i, row in enumerate(result["rows"])
                   if (not start or row["date"] >= start) and (not end or row["date"] <= end)]
        result["rows"] = [result["rows"][i] for i in indices]
        result["indicators"] = {key: [values[i] for i in indices] for key, values in indicators.items()}
        return result

    @app.get("/api/stocks/{code}/daily")
    def daily(code: str, start: Optional[str] = None, end: Optional[str] = None):
        return with_indicators(repo.daily(code), start, end)

    @app.get("/api/stocks/{code}/klines")
    def klines(code: str, period: Literal["d", "15m"] = "d", start: Optional[str] = None,
               end: Optional[str] = None):
        return with_indicators(repo.klines(code, period), start, end)

    @app.get("/api/stocks/{code}/neighbors")
    def neighbors(code: str):
        return repo.neighbors(code)

    @app.get("/api/stocks/{code}/replay-dates")
    def replay_dates(code: str):
        return repo.replay_dates(code)

    @app.post("/api/replays")
    def create_replay(body: ReplayRequest):
        ticks = repo.ticks(body.code, body.date)
        try:
            history = repo.daily(body.code)
        except (FileNotFoundError, ValueError) as exc:
            # Tick archives can cover years/stocks absent from the daily files.
            # Keep the original trajectory usable without inventing a reference.
            history = {"name": body.code, "rows": [],
                       "warnings": ["日 K 数据不可用，仍按成交记录回放：" + str(exc)]}
        session = ReplaySession(body.code, body.date, history["name"], ticks["ticks"], history["rows"],
                                warnings=list(history.get("warnings", [])) + list(ticks.get("warnings", [])))
        sessions.add(session)
        return session.frame()

    @app.post("/api/replays/{session_id}/control")
    def control(session_id: str, body: ControlRequest):
        session = sessions.get(session_id)
        result = session.control(body.action, body.value)
        return result if isinstance(result, dict) else session.frame()

    @app.get("/api/replays/{session_id}/frame")
    def frame(session_id: str):
        return sessions.get(session_id).frame()

    @app.delete("/api/replays/{session_id}")
    def delete_replay(session_id: str):
        sessions.remove(session_id)
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/practice", include_in_schema=False)
    def practice():
        return FileResponse(STATIC_DIR / "practice.html", headers={"Cache-Control": "no-cache"})

    @app.get("/update", include_in_schema=False)
    def update_page():
        return FileResponse(STATIC_DIR / "update.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/kline-update/config")
    def kline_update_config():
        return update_service.config()

    @app.get("/api/kline-update/positions")
    def kline_update_positions():
        return update_service.positions_status()

    @app.post("/api/kline-update/sync", status_code=202)
    def kline_update_sync(body: KlineSyncRequest):
        return update_service.start_sync(**body.model_dump())

    @app.get("/api/kline-update/jobs")
    def kline_update_jobs():
        return {"jobs": update_service.list_jobs()}

    @app.get("/api/kline-update/jobs/{job_id}")
    def kline_update_get(job_id: str):
        return update_service.get(job_id)

    @app.post("/api/kline-update/jobs", status_code=202)
    def kline_update_start(body: KlineUpdateRequest):
        return update_service.start(**body.model_dump())

    @app.post("/api/kline-update/jobs/{job_id}/cancel")
    def kline_update_cancel(job_id: str):
        return update_service.cancel(job_id)

    @app.post("/api/kline-update/jobs/{job_id}/retry", status_code=202)
    def kline_update_retry(job_id: str):
        return update_service.retry(job_id)

    @app.get("/api/paper/accounts")
    def paper_accounts(limit: int = Query(default=20, ge=1, le=100)):
        return {"accounts": paper_store().list_sessions(limit=limit)}

    @app.post("/api/paper/accounts")
    def paper_create(body: PaperCreateRequest):
        return paper_store().create(**body.model_dump())

    @app.get("/api/paper/accounts/{account_id}")
    def paper_get(account_id: str):
        return paper_store().get(account_id)

    @app.post("/api/paper/accounts/{account_id}/orders")
    def paper_order(account_id: str, body: PaperOrderRequest):
        return paper_store().order(account_id, **body.model_dump())

    @app.post("/api/paper/accounts/{account_id}/advance")
    def paper_advance(account_id: str, body: PaperAdvanceRequest):
        return paper_store().control(account_id, **body.model_dump())

    @app.post("/api/paper/accounts/{account_id}/switch")
    def paper_switch(account_id: str, body: PaperSwitchRequest):
        return PaperNavigator(paper_store(), repo).switch(account_id, **body.model_dump())

    @app.post("/api/paper/accounts/{account_id}/signals")
    def paper_signal(account_id: str, body: PaperSignalRequest):
        return SignalNavigator(paper_store(), repo, screen_service).open(account_id, **body.model_dump())

    @app.post("/api/paper/screens")
    def paper_screen(body: PaperScreenRequest):
        frame = paper_store().get(body.account_id)
        if frame["source_changed"]:
            raise PaperConflict("源数据已变化，请开始新练习后再筛选")
        completed = [row["date"] for row in frame["daily"]["rows"] if row["date"] < frame["date"]]
        if not completed:
            raise ValueError("当前时点以前没有已完成日 K，请选择有历史日 K 的练习")
        context = {"account_id": frame["id"], "as_of": frame["time"],
                   "daily_as_of": completed[-1], "window_start": completed[max(0, len(completed) - body.lookback)]}
        return screen_service.start(context, period=body.period, lookback=body.lookback)

    @app.get("/api/paper/screens/{job_id}")
    def paper_screen_get(job_id: str):
        return screen_service.get(job_id)

    @app.get("/api/paper/screens")
    def paper_screen_list(account_id: Optional[str] = Query(default=None, pattern=r"^[A-Za-z0-9_-]{8,100}$")):
        return {"jobs": screen_service.list_jobs(account_id)}

    @app.post("/api/paper/screens/{job_id}/cancel")
    def paper_screen_cancel(job_id: str):
        return screen_service.cancel(job_id)

    @app.get("/analysis01", include_in_schema=False)
    def analysis01():
        # A fixed generated artifact only; never accept a user-selected path.
        if ANALYSIS01_REPORT.is_file():
            return FileResponse(ANALYSIS01_REPORT, media_type="text/html", headers={"Cache-Control": "no-store"})
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>分析 1 · 报告尚未生成</title><body style="font-family:system-ui,sans-serif;'
            'max-width:680px;margin:80px auto;padding:24px;line-height:1.8;background:#f5f7fa;color:#243b53">'
            '<h1>分析 1 报告尚未生成</h1><p>完整验证报告生成后，可在这里查看放量时段、'
            '当天走势和后续交易日的统计结果。</p><p><a href="/">← 返回 K 线与分时回放</a></p></body></html>',
            status_code=404, headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app
