"""Shared run-control helpers for background pipeline jobs.

The database is the source of truth for a run (``search_runs.status``, ``stats``,
``errors``). This module holds only what cannot live there: which runs have a job
queued or running in *this* process, and which of them were asked to cancel.

It deliberately imports nothing from the pipeline services so every stage module can
use it without circular imports.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import SearchRun

# stats["stage"] values written while a run is in flight (read by the UI).
STAGE_QUEUED = "queued"
STAGE_SEARCHING = "searching"
STAGE_CRAWLING = "crawling"
STAGE_EXTRACTING = "extracting"
STAGE_DONE = "done"

CANCELLED_MESSAGE = "Cancelled by user"

_lock = threading.Lock()
_active: set[uuid.UUID] = set()  # runs with a job queued or running
_cancel_requested: set[uuid.UUID] = set()


def claim_run(run_id: uuid.UUID) -> bool:
    """Reserve a run for a job. False if it already has one queued or running."""
    with _lock:
        if run_id in _active:
            return False
        _active.add(run_id)
        _cancel_requested.discard(run_id)
        return True


def release_run(run_id: uuid.UUID) -> None:
    with _lock:
        _active.discard(run_id)
        _cancel_requested.discard(run_id)


def is_active(run_id: uuid.UUID) -> bool:
    with _lock:
        return run_id in _active


def request_cancel(run_id: uuid.UUID) -> bool:
    """Ask an active job to stop at its next checkpoint. False if no job is active."""
    with _lock:
        if run_id not in _active:
            return False
        _cancel_requested.add(run_id)
        return True


def is_cancel_requested(run_id: uuid.UUID) -> bool:
    with _lock:
        return run_id in _cancel_requested


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def update_progress(db: Session, run: SearchRun, **fields) -> None:
    """Merge ``fields`` into ``run.stats`` and commit so pollers can see them."""
    stats = dict(run.stats or {})
    stats.update(fields)
    run.stats = stats
    db.commit()


def _terminate(db: Session, run: SearchRun, status: str, message: str | None) -> SearchRun:
    errors = list(run.errors or [])
    if message:
        errors.append(message)
    stats = dict(run.stats or {})
    stats["stage"] = STAGE_DONE
    run.status = status
    run.errors = errors
    run.stats = stats
    run.finished_at = _utcnow()
    db.commit()
    db.refresh(run)
    return run


def fail_run(db: Session, run: SearchRun, message: str) -> SearchRun:
    return _terminate(db, run, "failed", message)


def cancel_run(db: Session, run: SearchRun) -> SearchRun:
    return _terminate(db, run, "cancelled", CANCELLED_MESSAGE)


def cancel_if_requested(db: Session, run: SearchRun) -> bool:
    """Checkpoint: if the user asked to cancel, mark the run cancelled and say so."""
    if not is_cancel_requested(run.id):
        return False
    cancel_run(db, run)
    return True
