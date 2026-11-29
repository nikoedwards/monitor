"""Bounded background analysis jobs, polled independently of HTTP requests.

Workers own their SQLite connection; request connections never escape their
lifetime. Successful analyses are persisted by the existing analysis helpers.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable

from fastapi import APIRouter, HTTPException

from .ai import analysis_trace, publish_finding
from .db import ResilientConnection

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="analysis")
_LOCK = threading.Lock()
_JOBS: dict[tuple[str, str], dict] = {}
router = APIRouter()
# Only active runs need listeners. A late subscriber can read the finished
# result immediately through its original, scope-aware analysis endpoint.
_ACTIVE_RUNS: dict[str, dict] = {}
_TTL = 24 * 60 * 60
logger = logging.getLogger(__name__)
timing_logger = logging.getLogger("uvicorn.error.monitor.analysis_jobs")


def analysis_job(conn: sqlite3.Connection, key: str, generate: Callable[[sqlite3.Connection], dict] | None = None,
                 *, start: bool = True, refresh: bool = False, revision: str | None = None,
                 request_id: str | None = None) -> dict:
    """Follow a stable request key, using revisions only to invalidate finished results."""
    path = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not path:
        if not start:
            return {}
        raise HTTPException(status_code=400, detail="后台分析需要文件数据库。")
    job_key = (path, key)
    with _LOCK:
        now = time.monotonic()
        for old_key, job in list(_JOBS.items()):
            if job["status"] != "running" and now - job["updated"] > _TTL:
                del _JOBS[old_key]
        job = _JOBS.get(job_key)
        duplicate = job is not None and request_id is not None and request_id == job["request_id"]
        if job and not duplicate and job["status"] != "running" and revision is not None and job["revision"] != revision:
            job = None
        if start and generate is not None and not duplicate and (job is None or (refresh and job["status"] != "running")):
            if sum(item["status"] == "running" for item in _JOBS.values()) >= 16:
                raise HTTPException(status_code=503, detail="分析任务较多，请稍后重试。")
            run_id = uuid.uuid4().hex
            job = {"status": "running", "updated": now, "revision": revision, "request_id": request_id,
                   "run_id": run_id, "trigger_trace": analysis_trace.get()}
            job["listeners"] = set()
            _ACTIVE_RUNS[run_id] = job
            _JOBS[job_key] = job
            timing_logger.info("AI background submitted trace=%s run=%s kind=%s",
                               analysis_trace.get(), run_id, key.partition(":")[0])
            _EXECUTOR.submit(_generate, path, key.partition(":")[0], job, generate)
        if job is None:
            return {}
        return {**job.get("result", {}), "generation": {
            "status": job["status"], "run_id": job["run_id"], "trigger_trace": job["trigger_trace"],
            **({"error": job["error"]} if job.get("error") else {}),
            **({"finding": job["finding"]} if job["status"] == "running" and job.get("finding") else {}),
        }}


@router.get("/api/analysis-jobs/{run_id}/wait")
async def wait_for_analysis(run_id: str, seen_finding: bool = False) -> dict:
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    listener = (loop, ready)
    with _LOCK:
        job = _ACTIVE_RUNS.get(run_id)
        if job is None:
            return {"settled": True}
        if job.get("finding") and not seen_finding:
            return {"settled": False, "finding_ready": True}
        listeners = job["listeners"]
        listeners.add(listener)
    try:
        await asyncio.wait_for(ready.wait(), timeout=20)
        with _LOCK:
            if job["status"] == "running":
                return {"settled": False, "finding_ready": bool(job.get("finding"))}
            return {"settled": True}
    except asyncio.TimeoutError:
        return {"settled": False}
    finally:
        with _LOCK:
            listeners.discard(listener)


def _notify(listeners):
    for loop, ready in listeners:
        try:
            loop.call_soon_threadsafe(ready.set)
        except RuntimeError:
            # A disconnected client's event loop may already be closed.
            if not loop.is_closed():
                raise


def _generate(path: str, kind: str, job: dict, generate: Callable[[sqlite3.Connection], dict]) -> None:
    started = time.monotonic()
    queue_ms = (started - job["updated"]) * 1000
    trace = analysis_trace.set(job["run_id"])

    def publish(finding):
        with _LOCK:
            if job.get("finding"):
                return
            job["finding"] = finding
            listeners = tuple(job["listeners"])
        _notify(listeners)

    publisher = publish_finding.set(publish)
    try:
        conn = sqlite3.connect(path, timeout=15, isolation_level=None, factory=ResilientConnection)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            result = generate(conn)
        finally:
            conn.close()
        with _LOCK:
            job.update(status="completed", result=result, updated=time.monotonic())
    except Exception:
        logger.exception("Background analysis failed")
        with _LOCK:
            job.update(status="failed", error="分析生成失败，请重试；已有结果仍可查看。", updated=time.monotonic())
    finally:
        with _LOCK:
            del _ACTIVE_RUNS[job["run_id"]]
            listeners = tuple(job["listeners"])
        _notify(listeners)
        publish_finding.reset(publisher)
        analysis_trace.reset(trace)
        timing_logger.info("AI background task trace=%s kind=%s status=%s queue_ms=%.1f run_ms=%.1f",
                           job["run_id"], kind, job["status"], queue_ms, (time.monotonic() - started) * 1000)
