# MVP FastAPI backend

FastAPI service for the Conference Organizer Lead Finder. Runs the PoC pipeline via `poc_bridge`, persists to Supabase, and exposes CRUD + export.

**Version:** 0.8.0

## Setup

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```

Repo-root `.env` must contain `DATABASE_URL`.

## Run

```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8001
```

- Docs: http://127.0.0.1:8001/docs  
- Health: http://127.0.0.1:8001/health  

Default port is **8001** (8000 often in use locally).

## Architecture

```text
backend/app/
  main.py                 FastAPI app + CORS for Streamlit
  api/                    REST routers
  models.py               SQLAlchemy models
  schemas/                Pydantic request/response
  services/
    poc_bridge.py         Imports poc/backend pipeline modules
    search_run.py         Search-only runs
    crawl_run.py          Crawl (parallel across sites) + block-list logic
    extract_run.py        Email extract + organizer persist
    pipeline_run.py       Stage orchestration (search → crawl → extract)
    job_runner.py         Background worker thread + restart recovery
    run_control.py        Cancel flags, progress updates, run status helpers
    exporter.py           Excel export from DB
```

Pipeline logic lives in `poc/backend/` and is loaded at runtime — no duplicate copy yet.

## API endpoints

### Health

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |

### Conferences

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/conferences` | List (filters: `field`, `region`, `status`, `has_email`) |
| POST | `/api/conferences` | Create |
| GET | `/api/conferences/{id}` | Detail + organizers + evidence + crawled pages |
| PATCH | `/api/conferences/{id}` | Update |
| POST | `/api/conferences/{id}/retry-crawl` | Clear `crawl_blocked` for re-crawl |
| GET | `/api/conferences/{id}/organizers` | List organizers |
| POST | `/api/conferences/{id}/organizers` | Add organizer + evidence |
| GET | `/api/conferences/{id}/evidence` | List evidence |

### Organizers

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/organizers` | List (`conference_id` filter) |
| POST | `/api/organizers` | Create + evidence |
| PATCH | `/api/organizers/{id}` | Update |
| POST | `/api/organizers/{id}/evidence` | Add evidence |

### Search runs

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/search-runs` | Create run; flags: `execute_search`, `execute_crawl`, `execute_extract`. **202** and queued in the background when any flag is set; `?wait=true` runs it synchronously (**201**). With no flag set it only stores the queries (**201**). |
| GET | `/api/search-runs` | List runs |
| GET | `/api/search-runs/{id}` | Detail + queries + hits + crawl data |
| GET | `/api/search-runs/{id}/status` | Lightweight progress poll: `status`, `stats` (incl. `stage`), `errors` |
| POST | `/api/search-runs/{id}/execute` | Search (if needed) + crawl + extract. **202** in the background; `?wait=true` for synchronous |
| POST | `/api/search-runs/{id}/cancel` | Stop a queued or running run (**200** if cancelled at once, **202** if it stops at its next checkpoint) |
| POST | `/api/search-runs/{id}/crawl` | Crawl selected sites (synchronous) |
| POST | `/api/search-runs/{id}/extract` | Extract emails from crawled pages (synchronous) |

`/crawl`, `/extract` and `/execute` return **409** while the run has a background job queued or running.

## Background runs

Pipeline runs execute on a worker thread inside the API process, so the HTTP request returns at once and the UI polls `/status`.

- **One run at a time.** A single worker drains a FIFO queue; extra runs wait with `status = pending` and `stats.stage = queued`. This keeps DuckDuckGo rate limits and browser memory in check.
- **Progress** is written to `search_runs.stats`: `stage` (`queued` → `searching` → `crawling` → `extracting` → `done`), `queries_total`, `sites_done`/`sites_total`, `pages_crawled`. `status` stays `running` for the whole pipeline and only becomes `completed`, `failed` or `cancelled` at the end.
- **Parallel crawl.** Up to `CRAWL_WORKERS` sites (default 3, max 8) are fetched at once. Only the network fetch runs in threads; all database writes stay on the job thread. Two sites on the same host are never fetched at the same time.
- **Cancel.** Checked between stages and before each site starts. Sites already being fetched finish; everything saved so far is kept and extraction is skipped. A crawl cannot be interrupted mid-search (the 30 queries run as one step).
- **Restarts.** The queue lives in memory. At startup, runs left `running` (or queued) by the previous process are marked `failed` ("Interrupted: the API restarted…"). That includes `uvicorn --reload` restarts on a code change. Run a single API process — `--workers N` would give each process its own queue and make startup recovery fail the other's runs.
- **Outgrowing it.** If the API moves somewhere that restarts often, or you add scheduled searches, replace the trigger with a separate worker process that polls `pending` runs (`SELECT … FOR UPDATE SKIP LOCKED`). A job is just a `run_id` plus the stages to run, so `execute_stages` stays unchanged.

### Export

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/export/leads.xlsx` | Primary leads Excel |

Organizer create (manual) requires nested `evidence` with `source_url` and `extracted_text_snippet`.

### Re-running extraction

`POST /api/search-runs/{id}/extract` (and `/execute`) can be repeated on the same run. It regenerates the run's machine-extracted organizers and their evidence, but keeps anything a human touched:

- Organizers created via the API, or edited via `PATCH /api/organizers/{id}`, carry `extraction_method = "manual"` and are never deleted or overwritten. If one of them is the primary lead, no other organizer is promoted for that conference.
- Conference statuses set during review (`verified`, `rejected`, `needs_review`, `crawl_blocked`) are not reset to `extracted`.

## Conference statuses

`discovered`, `official_site_found`, `crawled`, `extracted`, `crawl_blocked`, `needs_review`, `verified`, `rejected`

`crawl_blocked` — auto-crawl failed (403, empty, etc.); skipped on future runs until `retry-crawl`.

## Smoke tests

From repo root, with API running:

```powershell
python scripts/smoke_test_api.py
python scripts/smoke_test_search_runs.py
python scripts/smoke_test_crawl.py
python scripts/smoke_test_execute.py
python scripts/smoke_test_review.py
```
