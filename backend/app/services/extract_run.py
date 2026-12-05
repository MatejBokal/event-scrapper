from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, joinedload

from app.models import Conference, CrawledPage, Organizer, SearchRun, SourceEvidence
from app.services.poc_bridge import (
    CrawledPage as PocCrawledPage,
    SearchParams,
    apply_confidence,
    build_leads,
    classify_contact_quality,
    extract_emails_from_pages,
    get_conference_name,
    is_listing_domain,
    validate_hits,
)
from app.utils import normalize_official_url

EVIDENCE_SNIPPET_MAX = 500

# Organizers a human created or edited carry this extraction_method (the organizer
# PATCH endpoint sets it). Re-extraction never deletes or overwrites them.
MANUAL_METHOD = "manual"

# Conference statuses the pipeline may overwrite. Anything else (verified, rejected,
# needs_review, crawl_blocked) is a reviewer decision and must survive re-extraction.
PIPELINE_STATUSES = ("discovered", "official_site_found", "crawled", "extracted")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _clear_machine_organizers(
    db: Session,
    run: SearchRun,
) -> dict[tuple[uuid.UUID, str], Organizer]:
    """Remove this run's machine-extracted organizers and their evidence.

    Manually created or edited organizers are kept and returned, keyed by
    (conference_id, email). Evidence is deleted before the organizers: the FK is
    ON DELETE SET NULL, so deleting organizers first would orphan the evidence rows
    instead of removing them (and leave duplicates behind on every re-extract).
    """
    kept: dict[tuple[uuid.UUID, str], Organizer] = {}
    stale_ids: list[uuid.UUID] = []

    for organizer in db.scalars(select(Organizer).where(Organizer.search_run_id == run.id)).all():
        if organizer.extraction_method == MANUAL_METHOD:
            kept[(organizer.conference_id, organizer.email.strip().lower())] = organizer
        else:
            stale_ids.append(organizer.id)

    # Also sweeps evidence orphaned by earlier re-extracts (organizer_id already NULL).
    orphaned_or_stale = SourceEvidence.organizer_id.is_(None)
    if stale_ids:
        orphaned_or_stale = or_(orphaned_or_stale, SourceEvidence.organizer_id.in_(stale_ids))
    db.execute(
        delete(SourceEvidence).where(
            SourceEvidence.search_run_id == run.id,
            SourceEvidence.evidence_type == "email_extraction",
            orphaned_or_stale,
        )
    )
    if stale_ids:
        db.execute(delete(Organizer).where(Organizer.id.in_(stale_ids)))

    return kept


def _db_page_to_poc(page: CrawledPage, conference_url: str) -> PocCrawledPage:
    return PocCrawledPage(
        url=page.url,
        title=page.title or "",
        page_type=page.page_type or "",
        extracted_text=page.extracted_text or "",
        conference_url=conference_url,
        html="",
    )


def _persist_organizer(
    db: Session,
    run: SearchRun,
    conference: Conference,
    contact,
    *,
    contact_quality: str | None,
    is_primary: bool,
) -> Organizer:
    organizer = Organizer(
        id=uuid.uuid4(),
        conference_id=conference.id,
        search_run_id=run.id,
        name=None,
        role=None,
        email=contact.email.strip().lower(),
        contact_type=contact.contact_type,
        contact_quality=contact_quality,
        is_primary_lead=is_primary,
        confidence_score=contact.confidence,
        extraction_method=contact.extraction_method,
    )
    db.add(organizer)
    db.flush()
    return organizer


def _persist_organizer_evidence(
    db: Session,
    run: SearchRun,
    conference: Conference,
    organizer: Organizer,
    contact,
) -> None:
    snippet = (contact.evidence_snippet or "")[:EVIDENCE_SNIPPET_MAX].strip()
    if not snippet:
        return
    db.add(
        SourceEvidence(
            id=uuid.uuid4(),
            conference_id=conference.id,
            organizer_id=organizer.id,
            search_run_id=run.id,
            source_url=contact.source_url,
            source_title=contact.page_title,
            extracted_text_snippet=snippet,
            evidence_type="email_extraction",
        )
    )


def execute_extract_run(db: Session, run: SearchRun) -> SearchRun:
    run = db.scalar(
        select(SearchRun).where(SearchRun.id == run.id).options(joinedload(SearchRun.results))
    )
    if run is None:
        raise ValueError("Search run not found")

    pages = list(
        db.scalars(select(CrawledPage).where(CrawledPage.search_run_id == run.id)).all()
    )
    if not pages:
        raise ValueError("Search run has no crawled pages — run crawl first")

    params = SearchParams(
        field=run.field,
        region=run.region,
        selected_months=tuple(run.selected_months),
        contact_type=run.contact_type,
        max_conferences=run.max_conferences,
        manual_official_url=run.manual_official_url or "",
    )

    errors = list(run.errors or [])
    run.status = "running"
    db.commit()
    db.refresh(run)

    kept_organizers = _clear_machine_organizers(db, run)
    conferences_with_kept_primary = {
        conference_id
        for (conference_id, _email), organizer in kept_organizers.items()
        if organizer.is_primary_lead
    }

    pages_by_conference: dict[uuid.UUID, list[CrawledPage]] = {}
    for page in pages:
        pages_by_conference.setdefault(page.conference_id, []).append(page)

    all_contacts = []
    organizers_by_key: dict[tuple[uuid.UUID, str], Organizer] = {}

    for conference_id, conference_pages in pages_by_conference.items():
        conference = db.get(Conference, conference_id)
        if conference is None:
            continue

        poc_pages = [_db_page_to_poc(page, conference.official_url) for page in conference_pages]
        conference_name = get_conference_name(poc_pages) or conference.name

        raw_hits = extract_emails_from_pages(poc_pages, params, conference_name)
        contacts = validate_hits(raw_hits, params)
        contacts = [
            contact
            for contact in contacts
            if not is_listing_domain(contact.conference_url)
            and not is_listing_domain(contact.source_url)
        ]

        page_texts = {page.url: page.extracted_text or "" for page in poc_pages}
        contacts = apply_confidence(contacts, page_texts)
        all_contacts.extend(contacts)

        for contact in contacts:
            key = (conference_id, contact.email.strip().lower())
            if key in kept_organizers:
                continue  # a human-curated row already covers this email

            quality = classify_contact_quality(
                contact.email,
                contact.evidence_snippet,
                None,
            )
            organizer = _persist_organizer(
                db,
                run,
                conference,
                contact,
                contact_quality=quality,
                is_primary=False,
            )
            _persist_organizer_evidence(db, run, conference, organizer, contact)
            organizers_by_key[key] = organizer

    leads = build_leads(all_contacts, params)
    leads_persisted = 0

    for lead in leads:
        try:
            normalized = normalize_official_url(lead.conference_url)
        except ValueError:
            errors.append(f"Invalid lead conference URL: {lead.conference_url}")
            continue

        conference = db.scalar(
            select(Conference).where(Conference.official_url_normalized == normalized)
        )
        if conference is None:
            continue

        # A reviewer already picked the primary lead for this conference in this run;
        # a second primary would also violate idx_organizers_primary_lead_per_run.
        if conference.id in conferences_with_kept_primary:
            continue

        organizer = organizers_by_key.get((conference.id, lead.organizer_email.strip().lower()))
        if organizer is None:
            continue

        organizer.is_primary_lead = True
        organizer.name = lead.organizer_name
        organizer.role = lead.organizer_role
        organizer.contact_quality = lead.contact_quality
        organizer.confidence_score = lead.confidence
        if conference.status in PIPELINE_STATUSES:
            conference.status = "extracted"
        conference.confidence_score = lead.confidence
        if lead.conference_name:
            conference.name = lead.conference_name
        leads_persisted += 1

    stats = dict(run.stats or {})
    stats.update(
        {
            "emails_found": len(all_contacts),
            "leads_found": len(leads),
            "primary_leads_persisted": leads_persisted,
            "manual_organizers_kept": len(kept_organizers),
        }
    )

    run.stats = stats
    run.errors = errors
    run.status = "failed" if leads_persisted == 0 and not all_contacts else "completed"
    run.finished_at = _utcnow()
    db.commit()
    db.refresh(run)
    return run
