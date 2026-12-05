import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import conferences, export, organizers, search_runs
from app.services.job_runner import recover_interrupted_runs

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Background jobs live in this process only; anything still queued or running in
    # the database belongs to a process that no longer exists.
    try:
        recovered = recover_interrupted_runs()
        if recovered:
            logger.warning("Marked %d interrupted search run(s) as failed", recovered)
    except Exception:
        logger.exception("Could not check for interrupted search runs (is the database reachable?)")
    yield


app = FastAPI(
    title="Conference Organizer Lead Finder API",
    version="0.8.0",
    description=(
        "MVP Phases 1–6 — search, crawl, extract, review and export; "
        "crawl-blocked sites saved for manual review; pipeline runs execute in the background"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:8501",
        "http://localhost:8501",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(conferences.router, prefix="/api")
app.include_router(organizers.router, prefix="/api")
app.include_router(export.router, prefix="/api")
app.include_router(search_runs.router, prefix="/api")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
