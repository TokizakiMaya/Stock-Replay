"""One serial provider process per update job, reused across stocks."""
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
import uuid


def stop_process(process):
    if process.poll() is None:
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if process.poll() is None:
            process.kill()
    process.wait(timeout=10)


class FetchWorker:
    def __init__(self, command, root, options, timeout=180):
        self.command, self.root, self.options = command, Path(root), options
        self.timeout = timeout
        self.process = None
        self.temporary = None
        self.reader = None

    def _start(self):
        if self.process is not None and self.process.poll() is None:
            return
        self.close()
        self.temporary = tempfile.TemporaryDirectory(prefix="fetch-worker-", dir=str(self.root))
        self.directory = Path(self.temporary.name)
        self.log = (self.directory / "worker.log").open("w", encoding="utf-8")
        options = dict(self.options)
        options.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, bufsize=1)
        try:
            self.process = subprocess.Popen(self.command + ["--serve"], **options)
        except BaseException:
            self.close()
            raise
        self.responses = queue.Queue()
        stream, responses = self.process.stdout, self.responses

        def read():
            try:
                for line in stream:
                    responses.put(line)
            except (OSError, ValueError):
                pass
            finally:
                responses.put(None)

        self.reader = threading.Thread(target=read, daemon=True, name="kline-worker-output")
        self.reader.start()

    def fetch(self, code, period, start, end, cancel):
        from .kline_update import UpdateCancelled
        if cancel.is_set():
            raise UpdateCancelled()
        self._start()
        request_id = uuid.uuid4().hex
        output = self.directory / "result.json"
        output.unlink(missing_ok=True)
        request = {"request_id": request_id, "period": period, "code": code,
                   "start": start, "end": end, "output": str(output)}
        try:
            self.process.stdin.write(json.dumps(request) + "\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                if cancel.is_set():
                    raise UpdateCancelled()
                if time.monotonic() > deadline:
                    raise TimeoutError("接口超过 180 秒未完成，请稍后重试")
                try:
                    line = self.responses.get(timeout=0.1)
                except queue.Empty:
                    continue
                if line is None:
                    diagnostics = (self.directory / "worker.log").read_text(encoding="utf-8", errors="replace")
                    raise RuntimeError("拉取进程异常退出：" + diagnostics[-1500:])
                response = json.loads(line)
                if response.get("request_id") != request_id:
                    raise ValueError("拉取进程响应与请求不匹配")
                if cancel.is_set():
                    raise UpdateCancelled()
                if not response.get("ok"):
                    # The protocol is healthy; keep the process for the next stock.
                    error = ValueError(response.get("error") or "拉取失败")
                    error.worker_response = True
                    raise error
                return json.loads(output.read_text(encoding="utf-8"))
        except BaseException as exc:
            if not getattr(exc, "worker_response", False):
                self.close(force=True)
            raise

    def close(self, force=False):
        process, self.process = self.process, None
        try:
            if process is not None:
                if process.stdin:
                    try:
                        process.stdin.close()
                    except (OSError, ValueError):
                        pass
                if process.poll() is None and not force:
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
                if process.poll() is None:
                    stop_process(process)
                if self.reader:
                    self.reader.join(timeout=2)
                if process.stdout:
                    process.stdout.close()
        finally:
            if getattr(self, "log", None):
                self.log.close()
            if self.temporary:
                self.temporary.cleanup()
                self.temporary = None
            self.reader = None
