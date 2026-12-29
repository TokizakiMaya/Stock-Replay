"""Pairwise incremental updates and crash recovery for daily/minute bars."""
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from .kline_update import UpdateCancelled, atomic_json, merge_download, now, row_key, china_today
from .kline_positions import STANDARD_BITS, FULL_DAY_MASK

SLOT_BITS, FULL_DAY = STANDARD_BITS, FULL_DAY_MASK


class SyncRecoveryError(RuntimeError):
    """Do not process another stock until a prepared transaction is recovered."""


def _cleanup(directory):
    # Only remove files we created, never recurse into a computed directory.
    for name in ("d.json", "15m.json", "d.before.json", "15m.before.json", "journal.json"):
        (directory / name).unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError:
        pass


def _rollback(root, directory, journal):
    code = journal.get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("同步事务的股票代码无效")
    for period in journal["changed"]:
        if period not in ("d", "15m"):
            raise ValueError("同步事务的周期无效")
        destination = root / period / (code + "_kline.json")
        if journal["existed"][period]:
            backup = directory / (period + ".before.json")
            # Keep backups until the rollback is fully complete, so recovery
            # remains repeatable if the service stops during recovery itself.
            atomic_json(destination, json.loads(backup.read_text(encoding="utf-8")))
        else:
            destination.unlink(missing_ok=True)


def recover_transactions(root):
    """Caller owns the cross-process update lease before invoking recovery."""
    for directory in sorted((root / "transactions").glob("pair-*")):
        if not directory.is_dir():
            continue
        path = directory / "journal.json"
        if path.exists():
            journal = json.loads(path.read_text(encoding="utf-8"))
            if journal.get("phase") not in ("committed", "rolled_back"):
                _rollback(root, directory, journal)
                atomic_json(path, dict(journal, phase="rolled_back"))
        _cleanup(directory)


def _content(document):
    # A new check timestamp or coverage description alone is not a data change.
    return {key: document.get(key) for key in
            ("code", "name", "period", "source", "adjust", "volume_unit", "amount_unit", "data")}


def _empty_document(code, period):
    return {"code": code, "period": period, "source": "sohu" if period == "d" else "sina",
            "adjust": "unknown", "volume_unit": "hand" if period == "d" else "share",
            "amount_unit": "wan_yuan" if period == "d" else "yuan", "data": []}


def _plan_requests(before, coverage, target, bootstrap_start):
    daily = before.get("daily_latest")
    minute = (before.get("minute_latest") or "")[:10] or None
    complete = before.get("minute_complete_date")
    starts = {"d": min(target, daily or bootstrap_start),
              "15m": min(target, minute or complete or bootstrap_start)}
    daily_dates = set(coverage["daily_dates"])
    minute_masks = coverage["minute_masks"]
    missing = {
        "d": sorted(day for day in minute_masks if day not in daily_dates),
        "15m": sorted(day for day in daily_dates if minute_masks.get(day, 0) != FULL_DAY),
    }
    for period in ("d", "15m"):
        if missing[period]:
            starts[period] = min(starts[period], missing[period][0])
        elif target < china_today().isoformat():
            latest = daily if period == "d" else complete
            if latest and latest >= target:
                starts[period] = None
    return starts


def sync_one(service, job, code):
    positions = service.positions
    before = positions.snapshot(code)
    target = job["target_date"]
    state_path = service.root / "sync_state" / (code + ".json")
    if state_path.exists():
        try:
            previous = json.loads(state_path.read_text(encoding="utf-8"))
            if ((previous.get("checked_through") or "") >= target
                    and (previous.get("synced_through") or "") >= target
                    and previous.get("signatures") == before["signatures"]):
                return {"status": "empty", "rows": 0, "latest": previous.get("synced_through"),
                        **{key: previous.get(key) for key in ("daily_latest", "minute_latest", "synced_through")},
                        "message": "两周期已核验至本次目标，无需重复拉取",
                        "periods": {period: {"rows": 0} for period in ("d", "15m")}}
        except (OSError, ValueError):
            pass

    endpoints = [value for value in (before.get("daily_latest"), before.get("minute_complete_date"),
                                     (before.get("minute_latest") or "")[:10]) if value]
    if not before.get("daily_latest") or not before.get("minute_latest"):
        endpoints.append(job["bootstrap_start"])
    start = min(target, min(endpoints) if endpoints else job["bootstrap_start"])
    coverage = positions.coverage(code, start, target)
    starts = _plan_requests(before, coverage, target, job["bootstrap_start"])
    documents = {}
    for period in ("d", "15m"):
        if service.cancel_event.is_set():
            raise UpdateCancelled()
        with service.lock:
            job["current_period"] = period
        documents[period] = (service._download({"period": period, "start": starts[period], "end": target}, code)
                             if starts[period] is not None else _empty_document(code, period))

    if service.cancel_event.is_set():
        raise UpdateCancelled()
    current = positions.snapshot(code)
    if current["signatures"] != before["signatures"]:
        raise ValueError("拉取期间本地行情已变化，请重试以重新核验截止位置")
    daily_dates = set(coverage["daily_dates"])
    minute_masks = dict(coverage["minute_masks"])
    for row in documents["d"]["data"]:
        daily_dates.add(row_key(row, "d"))
    for row in documents["15m"]["data"]:
        stamp = row_key(row, "15m")
        day = stamp[:10]
        minute_masks[day] = minute_masks.get(day, 0) | SLOT_BITS.get(stamp[11:], 0)
    if not daily_dates and not minute_masks:
        raise ValueError("两个接口未返回可同步记录，无法确认共同截止位置")
    missing_minutes = sorted(day for day in daily_dates if minute_masks.get(day, 0) != FULL_DAY)
    missing_daily = sorted(day for day in minute_masks if day not in daily_dates)
    pending = None
    synced = max(daily_dates, default=None)
    if missing_minutes or missing_daily:
        parts = []
        if missing_minutes:
            parts.append("15 分钟缺口：" + "、".join(missing_minutes[:3]))
        if missing_daily:
            parts.append("日 K 缺口：" + "、".join(missing_daily[:3]))
        window = documents["15m"].get("coverage", {})
        if window.get("available_start") and start < window["available_start"][:10]:
            parts.append("新浪最近窗口未覆盖所需历史，无法自动补齐")
        reason = "；".join(parts)
        first_gap = min(missing_minutes + missing_daily)
        complete = {day for day in daily_dates if minute_masks.get(day, 0) == FULL_DAY}
        prefix = sorted(day for day in complete if day < first_gap)
        if (not prefix or any(day > first_gap for day in complete)
                or prefix[-1] <= (before.get("synced_through") or "")):
            raise ValueError("两周期未同步，保留原数据；" + reason)
        # A delayed endpoint must not block an otherwise complete new prefix.
        # Leave the unmatched tail out of BOTH overlays and eligible for retry.
        synced = prefix[-1]
        pending = "已成对更新至 " + synced + "，尾部尚未同步，请稍后重试；" + reason
        for period in ("d", "15m"):
            documents[period]["data"] = [row for row in documents[period]["data"]
                                         if row_key(row, period)[:10] <= synced]
    transactions = service.root / "transactions"
    transactions.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="pair-", dir=str(transactions)))
    changed, existed, results = [], {}, {}
    journal = None
    try:
        for period in ("d", "15m"):
            destination = service.root / period / (code + "_kline.json")
            staged = directory / (period + ".json")
            existed[period] = destination.exists()
            old = None
            if existed[period]:
                shutil.copyfile(str(destination), str(directory / (period + ".before.json")))
                shutil.copyfile(str(destination), str(staged))
                old = json.loads(destination.read_text(encoding="utf-8"))
            results[period] = merge_download(staged, documents[period], code, period, start, target,
                                             job["names"].get(code, ""))
            if results[period]["status"] == "updated":
                new = json.loads(staged.read_text(encoding="utf-8"))
                if old is None or _content(new) != _content(old):
                    changed.append(period)
        if service.cancel_event.is_set():
            raise UpdateCancelled()
        if positions.snapshot(code)["signatures"] != before["signatures"]:
            raise ValueError("保存前本地行情已变化，请重试")
        if changed:
            journal = {"code": code, "changed": changed, "existed": existed, "phase": "prepared"}
            atomic_json(directory / "journal.json", journal)
            # Foreground reads cannot observe the two individual replacements.
            with getattr(service.repo, "_lock", contextlib.nullcontext()):
                try:
                    for period in changed:
                        destination = service.root / period / (code + "_kline.json")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(str(directory / (period + ".json")), str(destination))
                    atomic_json(directory / "journal.json", dict(journal, phase="committed"))
                    journal = dict(journal, phase="committed")
                except BaseException as exc:
                    try:
                        _rollback(service.root, directory, journal)
                        atomic_json(directory / "journal.json", dict(journal, phase="rolled_back"))
                    except BaseException as recovery_error:
                        raise SyncRecoveryError("同步事务恢复未完成，已停止后续股票；重启服务后先恢复。"
                                                + str(recovery_error)) from exc
                    _cleanup(directory)
                    journal = None
                    raise
                service.repo.refresh(code)
        after = positions.snapshot(code)
        result = {"status": "updated" if changed else "empty",
                  "rows": sum(results[period]["rows"] for period in changed),
                  "latest": synced, "daily_latest": after.get("daily_latest"),
                  "minute_latest": after.get("minute_latest"), "synced_through": synced,
                  "periods": results, "coverage": documents["15m"].get("coverage"),
                  "requested_start": starts,
                  "message": "日 K 与完整 15 分钟 K 线共同截至 " + synced}
        if pending:
            result.update(status="failed", partial_sync=True, committed=bool(changed),
                          message=pending, error=pending)
        else:
            atomic_json(state_path, {**result, "code": code, "checked_through": target,
                                     "checked_at": now(), "job_id": job["id"],
                                     "signatures": after["signatures"]})
        return result
    finally:
        # A failed rollback must leave its journal/backups for startup recovery.
        if journal is None or journal.get("phase") == "committed":
            _cleanup(directory)
