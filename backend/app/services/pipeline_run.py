from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import SearchRun
from app.services.crawl_run import execute_crawl_run
from app.services.extract_run import execute_extract_run
from app.services.run_control import (
    STAGE_CRAWLING,
    STAGE_EXTRACTING,
    cancel_if_requested,
    fail_run,
    update_progress,
)
from app.services.search_run import execute_search_run


def execute_stages(
    db: Session,
    run: SearchRun,
    *,
    search: bool,
    crawl: bool,
    extract: bool,
) -> SearchRun:
    """Run the requested stages in order, leaving the run in a terminal status.

    Used by the background job and the synchronous ``?wait=true`` paths. Stages that are
    followed by another stage keep the run ``running`` (never ``completed``) so a poller
    cannot mistake a mid-pipeline checkpoint for the end. Cancellation is honoured
    between stages, and between sites while crawling.
    """
    if cancel_if_requested(db, run):
        return run

    run.status = "running"
    run.finished_at = None
    db.commit()

    if search:
        run = execute_search_run(db, run, execute_search=True, finalize=not (crawl or extract))

    if not (crawl or extract):
        return run

    if not run.results:
        return fail_run(db, run, "Search produced no results — cannot crawl or extract")

    if crawl:
        if cancel_if_requested(db, run):
            return run
        update_progress(db, run, stage=STAGE_CRAWLING)
        run = execute_crawl_run(db, run, finalize=not extract)
        if run.status != "running":  # failed, cancelled, or crawl-only and finished
            return run

    if extract:
        if cancel_if_requested(db, run):
            return run
        update_progress(db, run, stage=STAGE_EXTRACTING)
        run = execute_extract_run(db, run)

    return run


def execute_full_pipeline(db: Session, run: SearchRun) -> SearchRun:
    """Search (only if the run has no hits yet), then crawl, then extract."""
    return execute_stages(db, run, search=not run.results, crawl=True, extract=True)
