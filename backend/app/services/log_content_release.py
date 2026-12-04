"""One-click VACUUM that shrinks the main database after a verified content cleanup."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from contextlib import closing, suppress
from pathlib import Path

from app.services.log_content_cleanup import cleanup_status
from app.services.log_content_migration import _RESERVE_BYTES, _source_path, migration_status

_LOG = logging.getLogger(__name__)
_TABLE = "legacy_log_release"
_LOCK = threading.Lock()
_worker: threading.Thread | None = None

_ACTIVE_MIGRATION = {"scanning", "copying", "verifying"}


def _initial(reusable: int | None) -> dict:
    return {"state": "idle" if reusable else "unavailable", "reusable_bytes": reusable,
            "released_bytes": None, "elapsed_seconds": 0.0, "error": None}


def _persist(db: sqlite3.Connection, job: dict) -> None:
    db.execute(f"CREATE TABLE IF NOT EXISTS {_TABLE} (id INTEGER PRIMARY KEY, job TEXT NOT NULL)")
    db.execute(f"INSERT OR REPLACE INTO {_TABLE} VALUES (1, ?)", (json.dumps(job),))
    db.commit()


def _read(db: sqlite3.Connection) -> dict | None:
    exists = db.execute("SELECT 1 FROM sqlite_schema WHERE name = ?", (_TABLE,)).fetchone()
    row = db.execute(f"SELECT job FROM {_TABLE} WHERE id = 1").fetchone() if exists else None
    return json.loads(row[0]) if row else None


def _status() -> dict:
    source = _source_path()
    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
        job = _read(db)
    cleanup = cleanup_status()
    reusable = cleanup.get("reusable_bytes") if cleanup["state"] == "completed" else None
    if job is None:
        return _initial(reusable)
    if job["state"] == "releasing" and (_worker is None or not _worker.is_alive()):
        # The checkpoint row was written before VACUUM started; a crash leaves it behind.
        job = {**job, "state": "failed", "error": "服务重启中断了释放，可重试。"}
    elif job["state"] == "releasing":
        job = {**job, "elapsed_seconds": max(0.0, time.time() - job["started_at"])}
    return {key: value for key, value in job.items() if key != "started_at"}


def release_status() -> dict:
    with _LOCK:
        return _status()


def release_start() -> dict:
    global _worker
    with _LOCK:
        current = _status()
        if _worker is not None and _worker.is_alive() or current["state"] == "completed":
            return current
        if current["state"] == "unavailable" or not current["reusable_bytes"]:
            raise ValueError("需要先完成日志正文清理，且主库存在可复用空间。")
        if migration_status()["state"] in _ACTIVE_MIGRATION or cleanup_status()["state"] == "cleaning":
            raise ValueError("迁移或清理仍在进行，请等它们完成后再释放空间。")
        source = _source_path()
        # VACUUM rebuilds into a temporary file about the size of the shrunken database.
        needed = max(0, source.stat().st_size - current["reusable_bytes"]) + _RESERVE_BYTES
        available = shutil.disk_usage(source.parent).free
        if available < needed:
            raise RuntimeError(f"Insufficient disk space: need {needed} bytes free, have {available}.")
        job = {**current, "state": "releasing", "started_at": time.time(), "error": None}
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=rw", uri=True, timeout=1)) as db:
            _persist(db, job)
        _worker = threading.Thread(target=_run, args=(source, job), daemon=True, name="legacy-log-release")
        _worker.start()
        return _status()


def _run(source: Path, job: dict) -> None:
    try:
        with closing(sqlite3.connect(f"{source.as_uri()}?mode=rw", uri=True, timeout=30)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("VACUUM")
            freelist = db.execute("PRAGMA freelist_count").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            job = {**job, "state": "completed", "elapsed_seconds": time.time() - job["started_at"],
                   "released_bytes": max(0, job["reusable_bytes"] - freelist * page_size), "error": None}
            _persist(db, job)
            with suppress(sqlite3.Error):
                # Keep the cleanup card's "reusable" figure consistent with the shrunken file.
                db.execute("UPDATE legacy_log_cleanup SET job = json_set(job, '$.reusable_bytes', ?) WHERE id = 1",
                           (freelist * page_size,))
                db.commit()
    except Exception as exc:
        _LOG.exception("Legacy log release failed")
        try:
            with closing(sqlite3.connect(f"{source.as_uri()}?mode=rw", uri=True, timeout=1)) as db:
                _persist(db, {**job, "state": "failed", "elapsed_seconds": time.time() - job["started_at"],
                              "error": str(exc)})
        except sqlite3.Error:
            _LOG.exception("Could not record the release failure")


def release_shutdown() -> None:
    with _LOCK:
        worker = _worker
    if worker:
        worker.join(timeout=5)
