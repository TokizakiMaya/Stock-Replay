"""Exercise the real worker pipe without requests or market files."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from app.kline_update import UpdateCancelled
from app.kline_worker import FetchWorker


FIXTURE = """
import json, os, sys, time
from pathlib import Path
for line in sys.stdin:
    item = json.loads(line)
    if item["code"] == "000003":
        time.sleep(20)
    if item["code"] == "000004":
        print("not-json", flush=True)
        continue
    if item["code"] == "000002":
        print(json.dumps({"request_id": item["request_id"], "ok": False, "error": "upstream unavailable"}), flush=True)
        continue
    Path(item["output"]).write_text(json.dumps({"code": item["code"], "pid": os.getpid()}), encoding="utf-8")
    print(json.dumps({"request_id": item["request_id"], "ok": True}), flush=True)
"""


class FetchWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.script = self.root / "provider.py"
        self.script.write_text(FIXTURE, encoding="utf-8")
        options = {"cwd": str(self.root), "encoding": "utf-8", "errors": "replace"}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        self.worker = FetchWorker([sys.executable, "-u", str(self.script)], self.root, options)
        self.cancel = threading.Event()

    def tearDown(self):
        self.worker.close(force=True)
        self.temporary.cleanup()

    def fetch(self, code="000001"):
        return self.worker.fetch(code, "d", "2025-09-01", "2025-09-03", self.cancel)

    def test_reuses_process_across_successes_and_upstream_failure(self):
        first = self.fetch()
        with self.assertRaisesRegex(ValueError, "upstream unavailable"):
            self.fetch("000002")
        second = self.fetch("000005")
        self.assertEqual(first["pid"], second["pid"])
        self.assertEqual(second["code"], "000005")
        process = self.worker.process
        self.worker.close()
        self.assertIsNotNone(process.poll())
        self.assertEqual(list(self.root.glob("fetch-worker-*")), [])

    def test_cancel_stops_worker_and_later_request_starts_fresh_process(self):
        first = self.fetch()
        timer = threading.Timer(0.2, self.cancel.set)
        timer.start()
        try:
            with self.assertRaises(UpdateCancelled):
                self.fetch("000003")
        finally:
            timer.join()
        self.assertIsNone(self.worker.process)
        self.cancel.clear()
        self.assertNotEqual(first["pid"], self.fetch()["pid"])

    def test_timeout_and_bad_protocol_never_reuse_stale_result(self):
        self.fetch()
        with self.assertRaises(ValueError):
            self.fetch("000004")
        self.assertIsNone(self.worker.process)
        self.worker.timeout = 0.1
        with self.assertRaises(TimeoutError):
            self.fetch("000003")
        self.assertIsNone(self.worker.process)
        self.assertEqual(list(self.root.glob("fetch-worker-*")), [])


if __name__ == "__main__":
    unittest.main()
