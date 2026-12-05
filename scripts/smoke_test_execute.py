#!/usr/bin/env python3
"""Phase 5 smoke test: full pipeline as a background run (queue, poll, export)."""

from __future__ import annotations

import sys
import time

import httpx

BASE = "http://127.0.0.1:8001"
TERMINAL = ("completed", "failed", "cancelled")
POLL_SECONDS = 3.0
TIMEOUT_SECONDS = 900.0


def main() -> int:
    with httpx.Client(base_url=BASE, timeout=60.0) as client:
        print("Creating search run (search only, synchronous)...")
        create = client.post(
            "/api/search-runs",
            params={"wait": "true"},
            json={
                "field": "Healthcare",
                "region": "Slovenia",
                "selected_months": ["2026-06"],
                "max_conferences": 3,
                "manual_official_url": "https://www.slo-heart.org/simpozij/attr-cm-ljubljana-2026",
                "execute_search": True,
                "execute_crawl": False,
                "execute_extract": False,
            },
            timeout=600.0,
        )
        if create.status_code != 201:
            print(f"FAIL: create -> {create.status_code} {create.text}")
            return 1

        run_id = create.json()["id"]
        hits = create.json().get("stats", {}).get("search_hits", 0)
        print(f"OK: search run {run_id} with {hits} hits")

        if hits < 1:
            print("FAIL: no search hits to continue pipeline")
            return 1

        print("Queueing full pipeline in the background (crawl + extract, may take minutes)...")
        execute = client.post(f"/api/search-runs/{run_id}/execute")
        if execute.status_code != 202:
            print(f"FAIL: execute -> {execute.status_code} (expected 202) {execute.text}")
            return 1

        deadline = time.monotonic() + TIMEOUT_SECONDS
        last_stage = None
        body = None
        while time.monotonic() < deadline:
            status = client.get(f"/api/search-runs/{run_id}/status")
            if status.status_code != 200:
                print(f"FAIL: status -> {status.status_code} {status.text}")
                return 1
            body = status.json()
            stats = body.get("stats", {})
            stage = stats.get("stage")
            if stage != last_stage:
                print(
                    f"  status={body['status']} stage={stage} "
                    f"sites={stats.get('sites_done', 0)}/{stats.get('sites_total', 0)} "
                    f"pages={stats.get('pages_crawled', 0)}"
                )
                last_stage = stage
            if body["status"] in TERMINAL:
                break
            time.sleep(POLL_SECONDS)
        else:
            print(f"FAIL: run still {body['status'] if body else '?'} after {TIMEOUT_SECONDS:.0f}s")
            return 1

        stats = body.get("stats", {})
        print(
            f"OK: execute status={body['status']} "
            f"pages={stats.get('pages_crawled', 0)} "
            f"emails={stats.get('emails_found', 0)} "
            f"leads={stats.get('primary_leads_persisted', 0)}"
        )

        if body["status"] != "completed":
            print(f"FAIL: run ended {body['status']}: {body.get('errors')}")
            return 1
        if stats.get("pages_crawled", 0) < 1:
            print("FAIL: no pages crawled")
            return 1

        print("Checking export endpoint...")
        export = client.get("/api/export/leads.xlsx")
        if export.status_code != 200:
            print(f"FAIL: export -> {export.status_code}")
            return 1

        if len(export.content) < 100:
            print("FAIL: export file too small")
            return 1

        print(f"OK: export returned {len(export.content)} bytes")

    print("\nPhase 5 smoke test passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
