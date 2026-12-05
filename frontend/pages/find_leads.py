from __future__ import annotations

from datetime import datetime

import httpx
import streamlit as st

from lib.constants import PAGE_FIND, PAGE_REVIEW
from lib.nav import render_breadcrumbs, render_page_header
from lib.sidebar import api_ok
from lib.state import get_api
from options import FIELD_OPTIONS, MONTH_PICKER_HORIZON, REGION_OPTIONS

POLL_INTERVAL = "3s"


def _month_picker_options() -> dict[str, str]:
    options: dict[str, str] = {}
    year = datetime.now().year
    month = 1
    for _ in range(MONTH_PICKER_HORIZON):
        value = f"{year}-{month:02d}"
        label = datetime(year, month, 1).strftime("%B %Y")
        options[label] = value
        month += 1
        if month > 12:
            month = 1
            year += 1
    return options


def _default_month_labels(options: dict[str, str]) -> list[str]:
    now = datetime.now()
    defaults: list[str] = []
    year = now.year
    month = now.month
    for _ in range(3):
        value = f"{year}-{month:02d}"
        label = next((lbl for lbl, val in options.items() if val == value), None)
        if label:
            defaults.append(label)
        month += 1
        if month > 12:
            month = 1
            year += 1
    return defaults


def _in_progress(run: dict) -> bool:
    """A run the background worker has queued or is working on.

    A bare ``pending`` run (queries only, never queued) is not in progress.
    """
    stage = (run.get("stats") or {}).get("stage")
    status = run.get("status")
    return status == "running" or (status == "pending" and stage == "queued")


def _progress(run: dict) -> tuple[float, str]:
    """Map the run's stage and counters to a progress-bar fraction and label."""
    stats = run.get("stats") or {}
    stage = stats.get("stage")
    if stage == "queued":
        return 0.02, "Queued — waiting for the previous run to finish…"
    if stage == "searching":
        queries = stats.get("queries_total")
        return 0.10, f"Searching the web ({queries} queries)…" if queries else "Searching the web…"
    if stage == "crawling":
        total = stats.get("sites_total") or 0
        done = stats.get("sites_done") or 0
        pages = stats.get("pages_crawled") or 0
        if not total:
            return 0.15, "Preparing the sites to crawl…"
        return 0.15 + 0.70 * min(done / total, 1.0), f"Crawling sites — {done}/{total} done, {pages} pages"
    if stage == "extracting":
        return 0.92, "Extracting organizer contacts…"
    return 0.05, "Starting…"


def _adopt_running_run(api) -> None:
    """Follow a run that is still going after a page reload or from another tab."""
    if st.session_state.active_run_id:
        return
    try:
        runs = api.list_search_runs(limit=5)
    except Exception:
        return
    for run in runs:
        if _in_progress(run):
            st.session_state.active_run_id = run["id"]
            return


def _finish_run(api, run: dict) -> None:
    st.session_state.active_run_id = None
    try:
        st.session_state.last_run = api.get_search_run(run["id"])
    except Exception:
        st.session_state.last_run = run


@st.fragment(run_every=POLL_INTERVAL)
def _run_progress(api, run_id: str) -> None:
    """Polls the run every few seconds without re-running the rest of the page."""
    try:
        run = api.get_run_status(run_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            st.session_state.active_run_id = None
            st.rerun()
        st.warning(f"API error while checking the run: {exc}. Still trying…")
        return
    except Exception as exc:
        st.warning(f"Can't reach the API ({exc}). Still trying…")
        return

    if not _in_progress(run):
        _finish_run(api, run)
        st.rerun()  # full-page rerun: swaps this panel for the "Last run" summary

    value, label = _progress(run)
    st.progress(value, text=label)
    st.caption(f"Run `{run_id}` — you can leave this page; the run keeps going in the background.")
    if st.button("Cancel run", key="cancel_run"):
        try:
            api.cancel_run(run_id)
            st.info("Cancelling — a running crawl stops once the sites in progress finish.")
        except Exception as exc:
            st.error(f"Could not cancel: {exc}")


render_breadcrumbs(("Find leads", None))
render_page_header(
    "Find leads",
    "Run search → crawl → extract. Results appear under Review leads and Manual crawl.",
)

if not api_ok():
    st.stop()

api = get_api()
_adopt_running_run(api)
active_run_id = st.session_state.active_run_id

month_options = _month_picker_options()
default_labels = [lbl for lbl in _default_month_labels(month_options) if lbl in month_options]

col1, col2 = st.columns(2)
with col1:
    field = st.selectbox("Field", FIELD_OPTIONS)
with col2:
    region = st.selectbox("Region", REGION_OPTIONS)

selected_labels = st.multiselect(
    "Months",
    options=list(month_options.keys()),
    default=default_labels,
    help="Events in these months (from January of the current year).",
)
selected_months = [month_options[label] for label in selected_labels]

col3, col4 = st.columns(2)
with col3:
    max_conferences = st.slider("Max conferences", min_value=1, max_value=20, value=10)
with col4:
    manual_url = st.text_input(
        "Manual official URL (optional)",
        placeholder="https://example.org/conference-2026",
    )

if st.button(
    "Find leads",
    type="primary",
    use_container_width=True,
    disabled=bool(active_run_id),
    help="A run is already in progress." if active_run_id else None,
):
    if not selected_months:
        st.error("Select at least one month.")
    else:
        try:
            started = api.start_pipeline(
                field=field,
                region=region,
                selected_months=selected_months,
                max_conferences=max_conferences,
                manual_official_url=manual_url,
            )
        except Exception as exc:
            st.error(f"Could not start the run: {exc}")
        else:
            st.session_state.active_run_id = started["id"]
            st.session_state.last_run = None
            st.rerun()

if active_run_id:
    st.divider()
    st.subheader("Run in progress")
    _run_progress(api, active_run_id)
elif st.session_state.last_run:
    run = st.session_state.last_run
    stats = run.get("stats") or {}
    st.divider()
    st.subheader("Last run")
    status = run.get("status")
    if status == "failed":
        st.error("The run failed — see the errors below.")
    elif status == "cancelled":
        st.warning("The run was cancelled. Anything saved before it stopped is kept.")
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Search hits", stats.get("search_hits", 0))
    m2.metric("Pages crawled", stats.get("pages_crawled", 0))
    m3.metric("Emails found", stats.get("emails_found", 0))
    m4.metric("Leads saved", stats.get("primary_leads_persisted", 0))
    m5.metric("Blocked sites", stats.get("sites_crawl_blocked", 0))
    st.caption(f"Run `{run.get('id')}` · status **{status}**")
    if run.get("errors"):
        with st.expander("Errors / warnings", expanded=status == "failed"):
            for err in run["errors"]:
                st.write(err)
    st.page_link(PAGE_REVIEW, label="Go to Review leads →", icon="📋")
