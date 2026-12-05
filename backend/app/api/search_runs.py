import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import SearchRun
from app.schemas.search_run import SearchRunCreate, SearchRunDetail, SearchRunRead
from app.services.crawl_run import execute_crawl_run
from app.services.extract_run import execute_extract_run
from app.services.job_runner import start_job
from app.services.pipeline_run import execute_full_pipeline
from app.services.poc_bridge import SearchParams
from app.services.run_control import (
    STAGE_QUEUED,
    cancel_run,
    claim_run,
    is_active,
    release_run,
    request_cancel,
)
from app.services.search_run import (
    build_search_run_detail,
    create_search_run_record,
    execute_search_run,
    get_search_run_detail,
)

router = APIRouter(prefix="/search-runs", tags=["search-runs"])

WAIT_DESCRIPTION = (
    "Run synchronously and return the finished run (can take minutes). "
    "By default the run is queued in the background: the response is 202 and the run "
    "is followed via GET /search-runs/{id}/status."
)


def _get_run_or_404(db: Session, run_id: uuid.UUID) -> SearchRun:
    run = db.get(SearchRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Search run not found")
    return run


def _require_idle(run_id: uuid.UUID) -> None:
    if is_active(run_id):
        raise HTTPException(status_code=409, detail="This run is already queued or running")


def _queue_run(
    db: Session,
    run: SearchRun,
    *,
    search: bool,
    crawl: bool,
    extract: bool,
) -> None:
    """Mark the run queued and hand it to the background worker."""
    run_id = run.id
    if not claim_run(run_id):
        raise HTTPException(status_code=409, detail="This run is already queued or running")
    try:
        stats = dict(run.stats or {})
        stats["stage"] = STAGE_QUEUED
        run.status = "pending"
        run.stats = stats
        run.finished_at = None
        db.commit()
    except Exception:
        release_run(run_id)
        raise
    start_job(run_id, search=search, crawl=crawl, extract=extract)


def _detail(db: Session, run_id: uuid.UUID, *, what: str) -> SearchRunDetail:
    loaded = get_search_run_detail(db, run_id)
    if loaded is None:
        raise HTTPException(status_code=500, detail=f"Search run not found after {what}")
    return build_search_run_detail(db, loaded)


@router.get("", response_model=list[SearchRunRead])
def list_search_runs(
    limit: int = Query(default=20, le=100),
    db: Session = Depends(get_db),
) -> list[SearchRun]:
    return list(
        db.scalars(select(SearchRun).order_by(SearchRun.created_at.desc()).limit(limit)).all()
    )


@router.post("", response_model=SearchRunDetail, status_code=201)
def create_search_run(
    payload: SearchRunCreate,
    response: Response,
    wait: bool = Query(default=False, description=WAIT_DESCRIPTION),
    db: Session = Depends(get_db),
) -> SearchRunDetail:
    params = SearchParams(
        field=payload.field,
        region=payload.region,
        selected_months=tuple(payload.selected_months),
        contact_type=payload.contact_type,
        max_conferences=payload.max_conferences,
        manual_official_url=payload.manual_official_url.strip(),
    )
    run = create_search_run_record(db, params)
    db.commit()
    db.refresh(run)

    has_work = payload.execute_search or payload.execute_crawl or payload.execute_extract
    if has_work and not wait:
        _queue_run(
            db,
            run,
            search=payload.execute_search,
            crawl=payload.execute_crawl,
            extract=payload.execute_extract,
        )
        response.status_code = 202
        return _detail(db, run.id, what="queueing")

    run = execute_search_run(db, run, execute_search=payload.execute_search)
    db.refresh(run)

    if payload.execute_crawl or payload.execute_extract:
        if not run.results:
            raise HTTPException(
                status_code=400,
                detail="Search produced no results — cannot crawl or extract",
            )

    if payload.execute_crawl:
        try:
            run = execute_crawl_run(db, run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.execute_extract:
        try:
            run = execute_extract_run(db, run)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _detail(db, run.id, what="create")


@router.get("/{run_id}", response_model=SearchRunDetail)
def get_search_run(run_id: uuid.UUID, db: Session = Depends(get_db)) -> SearchRunDetail:
    run = get_search_run_detail(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Search run not found")
    return build_search_run_detail(db, run)


@router.get("/{run_id}/status", response_model=SearchRunRead)
def get_search_run_status(run_id: uuid.UUID, db: Session = Depends(get_db)) -> SearchRun:
    """Lightweight progress poll: status, stats (incl. ``stage``) and errors only."""
    return _get_run_or_404(db, run_id)


@router.post("/{run_id}/crawl", response_model=SearchRunDetail)
def crawl_search_run(run_id: uuid.UUID, db: Session = Depends(get_db)) -> SearchRunDetail:
    run = _get_run_or_404(db, run_id)
    _require_idle(run_id)
    if not run.results:
        raise HTTPException(status_code=400, detail="Run has no search results — execute search first")

    try:
        run = execute_crawl_run(db, run)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _detail(db, run.id, what="crawl")


@router.post("/{run_id}/extract", response_model=SearchRunDetail)
def extract_search_run(run_id: uuid.UUID, db: Session = Depends(get_db)) -> SearchRunDetail:
    run = _get_run_or_404(db, run_id)
    _require_idle(run_id)

    try:
        run = execute_extract_run(db, run)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _detail(db, run.id, what="extract")


@router.post("/{run_id}/execute", response_model=SearchRunDetail)
def execute_search_run_pipeline(
    run_id: uuid.UUID,
    response: Response,
    wait: bool = Query(default=False, description=WAIT_DESCRIPTION),
    db: Session = Depends(get_db),
) -> SearchRunDetail:
    run = _get_run_or_404(db, run_id)
    _require_idle(run_id)

    if not wait:
        _queue_run(db, run, search=not run.results, crawl=True, extract=True)
        response.status_code = 202
        return _detail(db, run.id, what="queueing")

    try:
        run = execute_full_pipeline(db, run)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return _detail(db, run.id, what="execute")


@router.post("/{run_id}/cancel", response_model=SearchRunRead)
def cancel_search_run(
    run_id: uuid.UUID,
    response: Response,
    db: Session = Depends(get_db),
) -> SearchRun:
    """Stop a queued or running run.

    A queued run is cancelled immediately. A running one stops at its next checkpoint
    (between stages, and between sites while crawling) and keeps what it saved so far;
    the response is 202 and its status becomes ``cancelled`` shortly after.
    """
    run = _get_run_or_404(db, run_id)
    if run.status not in ("pending", "running"):
        raise HTTPException(status_code=409, detail=f"Run is {run.status}; nothing to cancel")

    active = is_active(run_id)
    if active:
        request_cancel(run_id)
    if run.status == "pending" or not active:
        # Still queued (the worker skips it), or orphaned with no job behind it.
        return cancel_run(db, run)

    response.status_code = 202
    return run
