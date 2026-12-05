"""Background execution of pipeline runs.

Design: one daemon worker thread drains a FIFO queue, so at most one pipeline runs at a
time (keeps DuckDuckGo rate limits and browser memory in check; extra runs wait as
``pending`` / stage ``queued``). A job is just a ``run_id`` plus the stages to run — all
state lives in the database — so the trigger can later be swapped for a separate worker
process polling ``pending`` runs without touching the pipeline code.

The queue is in memory. A restart loses it, so ``recover_interrupted_runs`` marks
leftover runs as failed at startup. Run a single API process (no ``--workers N``).
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from dataclasses import dataclass

from sqlalchemy import select

from app.database import SessionLocal
from app.models import SearchRun
from app.services.pipeline_run import execute_stages
from app.services.run_control import (
    STAGE_DONE,
    STAGE_QUEUED,
    fail_run,
    release_run,
    update_progress,
)

logger = logging.getLogger(__name__)

INTERRUPTED_MESSAGE = "Interrupted: the API restarted while this run was queued or running"


@dataclass(frozen=True)
class Job:
    run_id: uuid.UUID
    search: bool
    crawl: bool
    extract: bool


_queue: queue.Queue[Job] = queue.Queue()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()


def start_job(run_id: uuid.UUID, *, search: bool, crawl: bool, extract: bool) -> None:
    """Queue a job. The caller must already hold the run via ``claim_run``."""
    _ensure_worker()
    _queue.put(Job(run_id=run_id, search=search, crawl=crawl, extract=extract))


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="pipeline-worker", daemon=True)
            _worker.start()


def _worker_loop() -> None:
    while True:
        job = _queue.get()
        try:
            _run_job(job)
        except Exception:  # _run_job already handles pipeline errors; never kill the worker
            logger.exception("Unexpected error in pipeline worker for run %s", job.run_id)
        finally:
            release_run(job.run_id)
            _queue.task_done()


def _run_job(job: Job) -> None:
    db = SessionLocal()
    try:
        run = db.get(SearchRun, job.run_id)
        if run is None or run.status == "cancelled":
            return  # deleted, or cancelled while it was still queued
        run = execute_stages(db, run, search=job.search, crawl=job.crawl, extract=job.extract)
        update_progress(db, run, stage=STAGE_DONE)
    except Exception as exc:
        logger.exception("Pipeline job failed for run %s", job.run_id)
        db.rollback()
        _record_failure(db, job.run_id, exc)
    finally:
        db.close()


def _record_failure(db, run_id: uuid.UUID, exc: Exception) -> None:
    message = str(exc) if isinstance(exc, ValueError) else f"Pipeline crashed: {type(exc).__name__}: {exc}"
    try:
        run = db.get(SearchRun, run_id)
        if run is not None:
            fail_run(db, run, message)
    except Exception:
        logger.exception("Could not record failure for run %s", run_id)
        db.rollback()


def recover_interrupted_runs() -> int:
    """Fail runs whose job died with the previous process. Call once at startup.

    ``running`` is always interrupted. ``pending`` is only interrupted when it was
    queued for a job (stage ``queued``); a queries-only run is legitimately pending.
    """
    with SessionLocal() as db:
        recovered = 0
        candidates = db.scalars(select(SearchRun).where(SearchRun.status.in_(("pending", "running")))).all()
        for run in candidates:
            queued = (run.stats or {}).get("stage") == STAGE_QUEUED
            if run.status == "running" or queued:
                fail_run(db, run, INTERRUPTED_MESSAGE)
                recovered += 1
        return recovered
