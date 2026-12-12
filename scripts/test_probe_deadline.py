"""A page fetch that never finishes must neither hold a run nor go unnoticed.

The Q1 crawl of 2026-12-11 sat for ~6 h on one page (championat.com): the keyword gate fetches the
start page and the site root before the 180 s site crawl timeout applies, and `requests` only times
out a *silent* connection, not a server that keeps sending a trickle. Nothing was printed meanwhile.
No network.

    python scripts/test_probe_deadline.py
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

import listgen.runner  # noqa: E402,F401  (same import order as the real entry point)
from backend import config, crawler, fetch_errors, pipeline  # noqa: E402
from backend.models import SelectedSite  # noqa: E402
from listgen.parallel import run_pipelined  # noqa: E402


class ProbeDeadline(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = config.PROBE_PAGE_TIMEOUT_SECONDS
        self.addCleanup(setattr, config, "PROBE_PAGE_TIMEOUT_SECONDS", self._saved)
        self._release = threading.Event()
        self.addCleanup(self._release.set)  # let any abandoned fetch thread end after the test

    def _hang(self, url: str, playwright=None):
        self._release.wait(30)
        return url, "<html></html>"

    def test_a_page_that_never_finishes_is_given_up_on_at_the_deadline(self) -> None:
        config.PROBE_PAGE_TIMEOUT_SECONDS = 5  # the lowest the code allows
        failures: list[str] = []
        with mock.patch.object(crawler, "fetch_single_page", side_effect=self._hang):
            started = time.perf_counter()
            page = crawler.probe_page("https://slow.example/x", failures=failures)
            elapsed = time.perf_counter() - started
        self.assertIsNone(page)
        self.assertEqual(failures, ["https://slow.example/x"])  # retryable: the site stays pending
        self.assertGreaterEqual(elapsed, 4.5)
        self.assertLess(elapsed, 8)

    def test_the_timeout_counts_as_a_retryable_failure_for_the_network_guard(self) -> None:
        config.PROBE_PAGE_TIMEOUT_SECONDS = 5
        before = fetch_errors.retryable_error_count()
        with mock.patch.object(crawler, "fetch_single_page", side_effect=self._hang):
            crawler.probe_page("https://slow.example/y", failures=[])
        self.assertEqual(fetch_errors.retryable_error_count(), before + 1)
        self.assertTrue(fetch_errors.is_retryable(crawler.ProbeTimeout("x")))

    def test_the_abandoned_fetch_cannot_keep_the_process_alive(self) -> None:
        config.PROBE_PAGE_TIMEOUT_SECONDS = 5
        with mock.patch.object(crawler, "fetch_single_page", side_effect=self._hang):
            crawler.probe_page("https://slow.example/z", failures=[])
        stuck = [t for t in threading.enumerate() if t.name == "probe-fetch" and t.is_alive()]
        self.assertTrue(stuck)
        self.assertTrue(all(t.daemon for t in stuck))

    def test_a_normal_fetch_is_unchanged(self) -> None:
        page_html = "<html><head><title>Conf</title></head><body>" + "hello " * 80 + "</body></html>"
        with mock.patch.object(crawler, "fetch_single_page", return_value=("https://ok.example/", page_html)):
            page = crawler.probe_page("https://ok.example/", failures=[])
        self.assertIsNotNone(page)
        self.assertEqual(page.title, "Conf")

    def test_other_errors_keep_their_old_meaning(self) -> None:
        failures: list[str] = []
        with mock.patch.object(crawler, "fetch_single_page", side_effect=requests.ConnectionError("dns")):
            self.assertIsNone(crawler.probe_page("https://down.example/", failures=failures))
        self.assertEqual(failures, ["https://down.example/"])
        failures = []
        with mock.patch.object(crawler, "fetch_single_page", side_effect=ValueError("bad page")):
            self.assertIsNone(crawler.probe_page("https://odd.example/", failures=failures))
        self.assertEqual(failures, [])  # not retryable: a verdict on the page

    def test_the_keyword_gate_leaves_a_hanging_site_pending_instead_of_rejecting_it(self) -> None:
        config.PROBE_PAGE_TIMEOUT_SECONDS = 5
        failures: list[str] = []
        site = SelectedSite(url="https://slow.example/hockey/", title="t", url_score=1.0)
        with mock.patch.object(crawler, "fetch_single_page", side_effect=self._hang):
            pages = pipeline._probe_start_and_root(site, failures)
        self.assertEqual(pages, [])
        self.assertTrue(failures)  # run_crawl_phase turns this into "could not be fetched", not a skip


class StallReport(unittest.TestCase):
    def test_a_job_that_does_not_finish_is_named_in_the_log(self) -> None:
        release = threading.Event()
        log: list[str] = []

        def work(job: str) -> str:
            if job == "stuck":
                release.wait(30)
            return job

        finished: list[str] = []

        def finish(job: str, outcome: str) -> None:
            finished.append(outcome)

        def watcher() -> None:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any("stuck" in line for line in log):
                time.sleep(0.05)
            release.set()

        threading.Thread(target=watcher, daemon=True).start()
        run_pipelined(
            ["stuck", "a", "b", "c"],
            prepare=lambda item: item,
            work=work,
            finish=finish,
            workers=2,
            log=log.append,
            describe=lambda job: f"https://{job}.example/",
            stall_report_seconds=0.3,
        )
        self.assertTrue(any("https://stuck.example/" in line and "Still waiting" in line for line in log), log)
        self.assertFalse(any("https://a.example/" in line for line in log))
        self.assertEqual(sorted(finished), ["a", "b", "c", "stuck"])

    def test_nothing_is_reported_when_jobs_finish_in_time(self) -> None:
        log: list[str] = []
        run_pipelined(
            list(range(6)),
            prepare=lambda item: item,
            work=lambda job: job,
            finish=lambda job, outcome: None,
            workers=3,
            log=log.append,
            stall_report_seconds=0.3,
        )
        self.assertEqual(log, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
