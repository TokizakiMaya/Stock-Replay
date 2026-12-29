"""Start with: python run.py [--config config.json] [--port 8765]."""

import argparse
import sys


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="本地股票日 K 与分时回放网页")
    parser.add_argument("--config", help="JSON 配置文件路径")
    parser.add_argument("--port", type=int, help="本地端口，默认 8765")
    args = parser.parse_args()
    try:
        import uvicorn
        from app.config import load_settings
        from app.main import create_app
    except ImportError as exc:
        print("缺少运行依赖，请先执行: python -m pip install -r requirements.txt", file=sys.stderr)
        print(str(exc), file=sys.stderr)
        return 1
    try:
        settings = load_settings(args.config)
        port = args.port or settings.port
        if not 1 <= port <= 65535:
            raise ValueError("端口必须在 1—65535 之间")
        app = create_app(settings)
    except (ValueError, OSError) as exc:
        print("配置错误: " + str(exc), file=sys.stderr)
        return 1
    print("Stock Replay: http://{}:{}".format(settings.host, port), flush=True)
    print("按 Ctrl+C 结束服务；历史源文件只读，网页更新写入独立更新目录。", flush=True)
    uvicorn.run(app, host=settings.host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
