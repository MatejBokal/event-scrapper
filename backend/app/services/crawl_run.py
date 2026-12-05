from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone

from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.models import Conference, CrawledPage, CrawlTarget, SearchResult, SearchRun, SourceEvidence
from app.services.poc_bridge import (
    CrawlSiteResult,
    SearchHit,
    SearchParams,
    SelectedSite,
    apply_geo_scoring,
    crawl_site,
    expand_sites_via_listings,
    filter_event_hits,
    get_conference_name,
    is_denylisted_domain,
    is_listing_domain,
    is_spam_domain,
    select_sites,
)
from app.services.run_control import (
    STAGE_CRAWLING,
    cancel_run,
    is_cancel_requested,
    update_progress,
)
from app.utils import normalize_official_url

logger = logging.getLogger(__name__)

EVIDENCE_SNIPPET_MAX = 500


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_manual_url(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    parsed = urlparse(cleaned)
    if not parsed.netloc:
        return None
    path = parsed.path.rstrip("/") or "/"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def _manual_selected_site(raw: str) -> tuple[SelectedSite | None, str | None]:
    normalized = _normalize_manual_url(raw)
    if not normalized:
        return None, None
    if is_spam_domain(normalized) or is_denylisted_domain(normalized):
        return None, f"Manual URL blocked (spam/denylist): {normalized}"
    return (
        SelectedSite(
            url=normalized,
            title="Manual official URL",
            url_score=999.0,
            snippet="",
            source="manual",
        ),
        None,
    )


def _prepend_manual_site(targets: list[SelectedSite], manual_site: SelectedSite) -> list[SelectedSite]:
    normalized = manual_site.url.rstrip("/")
    without_dup = [site for site in targets if site.url.rstrip("/") != normalized]
    return [manual_site, *without_dup]


def _hits_from_results(results: list[SearchResult]) -> list[SearchHit]:
    return [
        SearchHit(
            title=row.title or "",
            url=row.url,
            snippet=row.snippet or "",
            source_query=row.source_query or "",
            rank=row.rank or 0,
            url_score=float(row.url_score) if row.url_score is not None else 0.0,
        )
        for row in results
    ]


def _upsert_conference(
    db: Session,
    run: SearchRun,
    site: SelectedSite,
    pages,
) -> Conference:
    normalized = normalize_official_url(site.url)
    conference = db.scalar(
        select(Conference).where(Conference.official_url_normalized == normalized)
    )
    name = get_conference_name(pages) or site.title or normalized

    if conference is None:
        conference = Conference(
            id=uuid.uuid4(),
            name=name,
            field=run.field,
            region=run.region,
            official_url=site.url,
            official_url_normalized=normalized,
            status="crawled",
            first_seen_run_id=run.id,
        )
        db.add(conference)
    else:
        conference.name = name or conference.name
        conference.field = run.field
        conference.region = run.region
        conference.status = "crawled"
        conference.crawl_block_reason = None
        conference.crawl_http_status = None
        conference.crawl_block_detail = None
        conference.crawl_blocked_at = None
        if conference.first_seen_run_id is None:
            conference.first_seen_run_id = run.id

    db.flush()
    return conference


def _upsert_crawl_blocked(
    db: Session,
    run: SearchRun,
    site: SelectedSite,
    result: CrawlSiteResult,
) -> Conference:
    normalized = normalize_official_url(site.url)
    conference = db.scalar(
        select(Conference).where(Conference.official_url_normalized == normalized)
    )
    name = site.title or normalized
    reason = result.block_reason or "empty"
    detail = result.error_message

    if conference is None:
        conference = Conference(
            id=uuid.uuid4(),
            name=name,
            field=run.field,
            region=run.region,
            official_url=site.url,
            official_url_normalized=normalized,
            status="crawl_blocked",
            crawl_block_reason=reason,
            crawl_http_status=result.http_status,
            crawl_block_detail=detail,
            crawl_blocked_at=_utcnow(),
            first_seen_run_id=run.id,
        )
        db.add(conference)
    else:
        conference.name = name or conference.name
        conference.field = run.field
        conference.region = run.region
        conference.status = "crawl_blocked"
        conference.crawl_block_reason = reason
        conference.crawl_http_status = result.http_status
        conference.crawl_block_detail = detail
        conference.crawl_blocked_at = _utcnow()

    db.flush()
    return conference


def _is_crawl_blocked(db: Session, url: str) -> bool:
    try:
        normalized = normalize_official_url(url)
    except ValueError:
        return False
    conference = db.scalar(
        select(Conference).where(Conference.official_url_normalized == normalized)
    )
    return conference is not None and conference.status == "crawl_blocked"


def _persist_crawl_target(
    db: Session,
    run_id: uuid.UUID,
    site: SelectedSite,
    conference_id: uuid.UUID | None = None,
) -> CrawlTarget:
    target = CrawlTarget(
        id=uuid.uuid4(),
        search_run_id=run_id,
        conference_id=conference_id,
        url=site.url,
        title=site.title,
        source=site.source,
        discovered_from=site.discovered_from or None,
        url_score=site.url_score,
    )
    db.add(target)
    return target


def _persist_crawled_page(
    db: Session,
    run_id: uuid.UUID,
    conference_id: uuid.UUID,
    page,
) -> CrawledPage:
    crawled = CrawledPage(
        id=uuid.uuid4(),
        conference_id=conference_id,
        search_run_id=run_id,
        url=page.url,
        title=page.title,
        page_type=page.page_type,
        extracted_text=page.extracted_text,
    )
    db.add(crawled)

    snippet = (page.extracted_text or "")[:EVIDENCE_SNIPPET_MAX].strip()
    if snippet:
        db.add(
            SourceEvidence(
                id=uuid.uuid4(),
                conference_id=conference_id,
                search_run_id=run_id,
                source_url=page.url,
                source_title=page.title,
                extracted_text_snippet=snippet,
                evidence_type=page.page_type or "crawled_page",
            )
        )

    return crawled


def _fallback_official_sites(geo_scored: list[SearchHit], limit: int) -> list[SelectedSite]:
    seen: set[str] = set()
    sites: list[SelectedSite] = []

    for hit in sorted(geo_scored, key=lambda h: h.url_score, reverse=True):
        if is_listing_domain(hit.url):
            continue
        try:
            normalized = normalize_official_url(hit.url)
        except ValueError:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        sites.append(
            SelectedSite(
                url=hit.url,
                title=hit.title,
                url_score=hit.url_score,
                snippet=hit.snippet,
                source="search",
            )
        )
        if len(sites) >= limit:
            break

    return sites


def _link_targets_to_conference(
    db: Session,
    run_id: uuid.UUID,
    site_url: str,
    conference_id: uuid.UUID,
) -> None:
    for target in db.scalars(
        select(CrawlTarget).where(
            CrawlTarget.search_run_id == run_id,
            CrawlTarget.url == site_url,
        )
    ).all():
        target.conference_id = conference_id


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


@dataclass
class _CrawlTally:
    pages: int = 0
    conferences: int = 0
    blocked: int = 0
    skipped: int = 0
    sites_done: int = 0
    sites_total: int = 0
    cancelled: bool = False


def _prepare_site(
    db: Session,
    run: SearchRun,
    site: SelectedSite,
    errors: list[str],
    *,
    force: bool,
) -> str:
    """Record the crawl target and decide if the site needs a network crawl.

    Returns "crawl", "listing" (discovery-only domain) or "blocked" (skipped because an
    earlier run found it blocking bots; ``force`` overrides, used for the manual URL).
    """
    _persist_crawl_target(db, run.id, site)
    if is_listing_domain(site.url):
        return "listing"
    if not force and _is_crawl_blocked(db, site.url):
        errors.append(f"Skipped crawl (previously blocked): {site.url}")
        return "blocked"
    return "crawl"


def _fetch_site(
    site: SelectedSite,
    host_lock: threading.Lock,
    run_id: uuid.UUID,
) -> tuple[CrawlSiteResult | None, Exception | None]:
    """Network-only crawl, safe to run in a worker thread (touches no DB session).

    The lock keeps two sites on the same host from being crawled concurrently, so the
    per-page politeness delay inside ``crawl_site`` still holds per host. Returns
    ``(None, None)`` without fetching when the run was cancelled before this site started.
    """
    with host_lock:
        if is_cancel_requested(run_id):
            return None, None
        try:
            return crawl_site(site), None
        except Exception as exc:  # reported per site, never aborts the run
            return None, exc


def _persist_site_result(
    db: Session,
    run: SearchRun,
    site: SelectedSite,
    result: CrawlSiteResult | None,
    exc: Exception | None,
    errors: list[str],
) -> tuple[int, int, int]:
    """Store one site's crawl outcome. Returns (pages, conferences_upserted, blocked)."""
    if exc is not None or result is None:
        errors.append(f"Crawl failed for {site.url}: {exc}")
        blocked = _upsert_crawl_blocked(
            db,
            run,
            site,
            CrawlSiteResult(block_reason="exception", error_message=str(exc)),
        )
        _link_targets_to_conference(db, run.id, site.url, blocked.id)
        return 0, 0, 1

    if result.blocked:
        blocked = _upsert_crawl_blocked(db, run, site, result)
        _link_targets_to_conference(db, run.id, site.url, blocked.id)
        label = result.http_status or result.block_reason
        errors.append(f"Crawl blocked ({label}): {site.url}")
        return 0, 0, 1

    if not result.pages:
        return 0, 0, 0

    conference = _upsert_conference(db, run, site, result.pages)
    _link_targets_to_conference(db, run.id, site.url, conference.id)

    for page in result.pages:
        _persist_crawled_page(db, run.id, conference.id, page)

    return len(result.pages), 1, 0


def _crawl_sites(
    db: Session,
    run: SearchRun,
    sites: list[SelectedSite],
    errors: list[str],
    tally: _CrawlTally,
    *,
    manual_normalized: str | None,
    stop_after_first_pages: bool = False,
) -> None:
    """Crawl ``sites`` with a small thread pool; all DB work stays on this thread.

    Fetching is the slow, I/O-bound part (page delays + Playwright), so it runs in
    parallel across sites. Results are persisted here as they complete, and progress is
    committed after each site so the UI can show it. ``stop_after_first_pages`` ends the
    pass as soon as one site yields pages (used by the fallback retry pass).
    """
    run_id = run.id
    to_crawl: list[SelectedSite] = []
    tally.sites_total += len(sites)

    for site in sites:
        force = False
        if manual_normalized:
            try:
                force = normalize_official_url(site.url) == manual_normalized
            except ValueError:
                force = False
        outcome = _prepare_site(db, run, site, errors, force=force)
        if outcome == "crawl":
            to_crawl.append(site)
        else:
            tally.sites_done += 1
            if outcome == "blocked":
                tally.skipped += 1

    update_progress(
        db,
        run,
        stage=STAGE_CRAWLING,
        sites_total=tally.sites_total,
        sites_done=tally.sites_done,
        pages_crawled=tally.pages,
    )
    if not to_crawl:
        return

    host_locks = {_host(site.url): threading.Lock() for site in to_crawl}
    workers = max(1, min(settings.crawl_workers, len(to_crawl)))

    # Leaving the `with` block waits for any fetch already in flight (bounded by one
    # site's crawl); sites that never started are dropped via future.cancel().
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="crawl") as pool:
        futures = {
            pool.submit(_fetch_site, site, host_locks[_host(site.url)], run_id): site
            for site in to_crawl
        }
        for future in as_completed(futures):
            site = futures[future]
            result, exc = future.result()
            if result is None and exc is None:  # skipped: cancelled before it started
                tally.cancelled = True
                for pending in futures:
                    pending.cancel()
                break
            pages, conferences, blocked = _persist_site_result(db, run, site, result, exc, errors)
            tally.pages += pages
            tally.conferences += conferences
            tally.blocked += blocked
            tally.sites_done += 1
            update_progress(
                db,
                run,
                stage=STAGE_CRAWLING,
                sites_total=tally.sites_total,
                sites_done=tally.sites_done,
                pages_crawled=tally.pages,
            )

            stop = False
            if is_cancel_requested(run_id):
                tally.cancelled = True
                stop = True
            elif stop_after_first_pages and tally.pages > 0:
                stop = True
            if stop:
                for pending in futures:
                    pending.cancel()
                break


def execute_crawl_run(db: Session, run: SearchRun, *, finalize: bool = True) -> SearchRun:
    """Crawl the run's selected sites and persist conferences, pages and evidence.

    ``finalize=False`` is for a pipeline that continues with extraction: when pages were
    crawled the run stays ``running`` rather than ``completed``. Failure and
    cancellation are always terminal. Cancellation is checked between sites.
    """
    run = db.scalar(
        select(SearchRun).where(SearchRun.id == run.id).options(joinedload(SearchRun.results))
    )
    if run is None:
        raise ValueError("Search run not found")
    if not run.results:
        raise ValueError("Search run has no results — run search first")

    params = SearchParams(
        field=run.field,
        region=run.region,
        selected_months=tuple(run.selected_months),
        contact_type=run.contact_type,
        max_conferences=run.max_conferences,
        manual_official_url=run.manual_official_url or "",
    )

    errors = list(run.errors or [])
    manual_site, manual_error = _manual_selected_site(params.manual_official_url)
    if manual_error:
        errors.append(manual_error)

    run.status = "running"
    db.commit()
    db.refresh(run)

    raw_hits = _hits_from_results(run.results)
    filtered_hits, _filtered_out = filter_event_hits(raw_hits, params)
    geo_scored = apply_geo_scoring(filtered_hits, params)
    selected, _skipped = select_sites(geo_scored, params)

    if manual_site and is_listing_domain(manual_site.url):
        selected = _prepend_manual_site(selected, manual_site)

    crawl_targets, listing_sources, _discoveries, listing_errors = expand_sites_via_listings(
        selected,
        params,
    )
    errors.extend(listing_errors)

    for listing in listing_sources:
        _persist_crawl_target(db, run.id, listing)

    if manual_site and not is_listing_domain(manual_site.url):
        crawl_targets = _prepend_manual_site(crawl_targets, manual_site)

    if not crawl_targets:
        crawl_targets = _fallback_official_sites(geo_scored, params.max_conferences)
        if crawl_targets:
            errors.append(
                "Listing discovery found no official URLs; used top non-listing search hits instead"
            )

    if not crawl_targets:
        errors.append("No official conference sites to crawl")
        run.status = "failed"
        run.errors = errors
        run.finished_at = _utcnow()
        db.commit()
        db.refresh(run)
        return run

    run_id = run.id
    if is_cancel_requested(run_id):  # cancelled while listing pages were being resolved
        run.errors = errors
        return cancel_run(db, run)

    manual_normalized = None
    if manual_site:
        try:
            manual_normalized = normalize_official_url(manual_site.url)
        except ValueError:
            manual_normalized = None

    tally = _CrawlTally()
    tried_urls = {site.url.rstrip("/") for site in crawl_targets}
    _crawl_sites(db, run, crawl_targets, errors, tally, manual_normalized=manual_normalized)

    if tally.pages == 0 and not tally.cancelled:
        retry_targets = [
            site
            for site in _fallback_official_sites(geo_scored, params.max_conferences)
            if site.url.rstrip("/") not in tried_urls
        ]
        if retry_targets:
            errors.append(
                "First crawl pass returned no pages; retrying with alternate non-listing search hits"
            )
            _crawl_sites(
                db,
                run,
                retry_targets,
                errors,
                tally,
                manual_normalized=None,
                stop_after_first_pages=True,
            )

    stats = dict(run.stats or {})
    stats.update(
        {
            "sites_selected": len(crawl_targets),
            "pages_crawled": tally.pages,
            "conferences_upserted": tally.conferences,
            "sites_crawl_blocked": tally.blocked,
            "sites_skipped_blocked": tally.skipped,
        }
    )
    run.stats = stats
    run.errors = errors

    if tally.cancelled:
        return cancel_run(db, run)

    if tally.pages == 0:
        run.status = "failed" if errors else "completed"  # nothing to extract either way
    elif finalize:
        run.status = "completed"
    else:
        run.status = "running"  # extraction follows
    run.finished_at = None if run.status == "running" else _utcnow()
    db.commit()
    db.refresh(run)
    return run
