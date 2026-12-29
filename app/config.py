"""Configuration for the local, read-only market data repository."""
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Union


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEGMENTS = (
    "20200102_20200123", "20200203_20210210", "20210218_20220128",
    "20220207_20230120", "20230130_20240208", "20240219_20250127",
    "20250205_20260213", "20260224_20261215",
)
SEGMENTS_15M = SEGMENTS[3:]
# Market files stay on the user's disk; config.json can point to another drive.
DATA_ROOT = Path(r"D:\work\python_work\stock_tool")


def _path(value, label):
    if not isinstance(value, (str, Path)) or (isinstance(value, str) and not value.strip()):
        raise ValueError(label + " 必须是非空路径字符串")
    try:
        return Path(value).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError(label + " 路径无效：" + str(exc)) from exc


@dataclass
class Settings:
    """Local browser service; host accepts only 127.0.0.1 or localhost.

    The rebuildable cache must be outside every configured source directory.
    """
    history_dirs: List[Path] = field(default_factory=lambda: [DATA_ROOT / "a_stock_history" / part for part in SEGMENTS])
    history_15m_dirs: List[Path] = field(default_factory=lambda: [DATA_ROOT / "a_stock_history_15m" / part for part in SEGMENTS_15M])
    tick_root: Path = DATA_ROOT / "a_stock_tick"
    cache_dir: Path = PROJECT_ROOT / ".cache"
    paper_db: Path = PROJECT_ROOT / "local_data" / "paper.sqlite3"
    host: str = "127.0.0.1"
    port: int = 8765
    daily_cache_size: int = 16
    tick_cache_size: int = 8
    index_refresh_seconds: float = 15.0
    kline_project_dir: Path = DATA_ROOT
    kline_python: Path = Path(sys.executable)
    kline_update_dir: Path = PROJECT_ROOT / "local_data" / "kline_updates"

    @property
    def all_history_dirs(self):
        return self.history_dirs + [self.kline_update_dir / "d"]

    @property
    def all_history_15m_dirs(self):
        return self.history_15m_dirs + [self.kline_update_dir / "15m"]

    def __post_init__(self):
        for key in ("history_dirs", "history_15m_dirs"):
            paths = getattr(self, key)
            if not isinstance(paths, (list, tuple)):
                raise ValueError(key + " 必须是目录列表")
            setattr(self, key, [_path(path, key) for path in paths])
        self.tick_root = _path(self.tick_root, "tick_root")
        self.cache_dir = _path(self.cache_dir, "cache_dir")
        self.paper_db = _path(self.paper_db, "paper_db")
        for key in ("kline_project_dir", "kline_python", "kline_update_dir"):
            setattr(self, key, _path(getattr(self, key), key))
        if not isinstance(self.host, str) or self.host not in ("127.0.0.1", "localhost"):
            raise ValueError("host 仅支持本机地址 127.0.0.1 或 localhost")
        for source in self.history_dirs + self.history_15m_dirs + [self.tick_root]:
            if self.kline_update_dir == source or source in self.kline_update_dir.parents or self.kline_update_dir in source.parents:
                raise ValueError("kline_update_dir 必须与原行情目录分开：" + str(source))
            if self.cache_dir == source or source in self.cache_dir.parents:
                raise ValueError("cache_dir 不能位于源数据目录内：" + str(source))
            if self.paper_db == source or source in self.paper_db.parents:
                raise ValueError("paper_db 不能位于源数据目录内：" + str(source))
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535:
            raise ValueError("port 必须是 1 至 65535 的整数")
        for key in ("daily_cache_size", "tick_cache_size"):
            value = getattr(self, key)
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 1024:
                raise ValueError(key + " 必须是 1 至 1024 的整数")
        if isinstance(self.index_refresh_seconds, bool) or not isinstance(self.index_refresh_seconds, (int, float)) or not 0 <= self.index_refresh_seconds <= 3600:
            raise ValueError("index_refresh_seconds 必须在 0 至 3600 之间")


def load_settings(path: Optional[Union[str, Path]] = None) -> Settings:
    explicit = path is not None
    config_path = _path(path, "配置文件") if explicit else PROJECT_ROOT / "config.json"
    if not config_path.is_file():
        if explicit:
            raise FileNotFoundError("配置文件不存在：" + str(config_path))
        return Settings()
    try:
        values = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("无法读取 JSON 配置：" + str(exc)) from exc
    if not isinstance(values, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象")
    known = set(Settings.__dataclass_fields__)
    unknown = set(values) - known
    if unknown:
        raise ValueError("未知配置项：" + ", ".join(sorted(unknown)))
    def relative(value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("数据与缓存目录必须是非空字符串")
        try:
            parsed = Path(value).expanduser()
            return parsed if parsed.is_absolute() else config_path.parent / parsed
        except (RuntimeError, ValueError) as exc:
            raise ValueError("配置目录路径无效：" + str(exc)) from exc
    for key in ("history_dirs", "history_15m_dirs"):
        if key in values:
            if not isinstance(values[key], list):
                raise ValueError(key + " 必须是目录列表")
            values[key] = [relative(item) for item in values[key]]
    for key in ("tick_root", "cache_dir", "paper_db", "kline_project_dir", "kline_python", "kline_update_dir"):
        if key in values:
            values[key] = relative(values[key])
    return Settings(**values)
