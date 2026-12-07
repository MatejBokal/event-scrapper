"""A failed fetch must not count as a finished site, and old victims can be re-queued.

No network: fetches, the connectivity check and the crawl phase are faked. The runner,
journal, checkpoint, skip log and workbook writer are the real ones.

    python scripts/test_fetch_guard.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))
sys.path.insert(0, str(ROOT / "scripts"))

from backend import crawler, fetch_errors, pipeline  # noqa: E402
from backend.models import PipelineResult, SearchParams, SelectedSite  # noqa: E402

import test_parallel_crawl as base  # noqa: E402
from listgen import netguard, requeue, runner  # noqa: E402
from listgen.export import read_workbook  # noqa: E402


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


def _params() -> SearchParams:
    return SearchParams(
        field="Healthcare",
        region="Germany",
        selected_months=("2027-01",),
        contact_type="any",
        max_conferences=0,
        target_city="Berlin",
        city_allowlist=("Berlin",),
        event_keywords=("congress",),
    )


class ClassificationTests(unittest.TestCase):
    def test_only_failures_that_may_pass_later_are_retryable(self) -> None:
        for exc in (requests.ConnectionError(), requests.ReadTimeout(), requests.ConnectTimeout(),
                    _http_error(503), _http_error(429)):
            self.assertTrue(fetch_errors.is_retryable(exc), repr(exc))
        for exc in (_http_error(404), _http_error(403), _http_error(410), ValueError("bad page")):
            self.assertFalse(fetch_errors.is_retryable(exc), repr(exc))

    def test_swallowed_http_errors_are_still_counted(self) -> None:
        session = mock.Mock()
        session.get.side_effect = requests.ConnectionError()
        before = fetch_errors.retryable_error_count()
        with self.assertRaises(requests.ConnectionError):
            crawler._fetch_html_http("https://example.de/", session)
        self.assertEqual(fetch_errors.retryable_error_count(), before + 1)

    def test_probe_page_reports_only_retryable_failures(self) -> None:
        for exc, expected in ((requests.ConnectionError(), ["https://a.de/x"]), (_http_error(404), [])):
            failures: list[str] = []
            with mock.patch.object(crawler, "fetch_single_page", side_effect=exc):
                self.assertIsNone(crawler.probe_page("https://a.de/x", failures=failures))
            self.assertEqual(failures, expected, repr(exc))


class CrawlPhaseTests(unittest.TestCase):
    def _run(self, exc: Exception):
        events: list[tuple[str, dict]] = []
        with mock.patch.object(crawler, "fetch_single_page", side_effect=exc):
            result = pipeline.run_crawl_phase(
                [SelectedSite(url="https://www.some-congress.de/event", title="t", url_score=1.0)],
                _params(),
                on_progress=lambda stage, payload: events.append((stage, payload)),
            )
        return result, {stage: payload for stage, payload in events}

    def test_network_failure_is_not_a_keyword_verdict(self) -> None:
        result, events = self._run(requests.ConnectionError())
        self.assertEqual(result.unreachable_urls, ["https://www.some-congress.de/event"])
        self.assertIn("fetch_failed", events)
        self.assertNotIn("keyword_rejected", events)

    def test_missing_page_is_still_rejected(self) -> None:
        result, events = self._run(_http_error(404))
        self.assertEqual(result.unreachable_urls, [])
        self.assertEqual(events["keyword_rejected"]["reason"], "no_pages")


# --------------------------------------------------------------------------- run_bulk with fakes
class World:
    """What each fake site does right now, and whether the connection is up."""

    def __init__(self) -> None:
        self.unreachable: set[str] = set()   # site fails although we are online
        self.old_outage: set[str] = set()    # pre-fix behaviour: logged no_pages, marked done
        self.no_keyword: set[str] = set()
        self.drop_during: set[str] = set()   # no date found AND a fetch error on the way
        self.gateway_empty = False
        self.gateway_error = False
        self.down = False
        self.checks_until_up = 0
        self.fetched: list[str] = []

    def network_is_up(self, timeout: float = 5.0) -> bool:
        if self.down and self.checks_until_up > 0:
            self.checks_until_up -= 1
            if self.checks_until_up == 0:
                self.down = False
        return not self.down

    def patches(self, sites: list[SelectedSite]):
        discovery, crawl_ok, gateway_ok = base.make_fakes(base.Probe(), sites)

        def crawl_phase(targets, params, on_progress=None):
            result = PipelineResult(params=params)
            for site in targets:
                host = urlparse(site.url).netloc
                self.fetched.append(host)
                if self.down or host in self.unreachable:
                    fetch_errors.note(requests.ConnectionError())
                    result.unreachable_urls.append(site.url)
                    continue
                if host in self.old_outage or host in self.no_keyword:
                    reason = "no_pages" if host in self.old_outage else "missing_event_keyword"
                    on_progress("keyword_rejected", {"message": reason, "url": site.url, "reason": reason})
                    continue
                if host in self.drop_during:
                    fetch_errors.note(requests.ConnectionError())
                    result.crawled_pages.append(base._page(site, "Berlin Healthcare Congress."))
                    continue
                single = crawl_ok([site], params, on_progress)
                result.crawled_pages += single.crawled_pages
                result.contacts += single.contacts
                result.leads += single.leads
            return result

        def gateway(site, params):
            self.fetched.append(urlparse(site.url).netloc)
            if self.down or self.gateway_error:
                fetch_errors.note(requests.ConnectionError())
                return [], []
            return ([], []) if self.gateway_empty else gateway_ok(site, params)

        return [
            mock.patch.object(runner, "run_discovery", discovery),
            mock.patch.object(runner, "run_crawl_phase", crawl_phase),
            mock.patch.object(runner, "resolve_gateway_site", gateway),
            mock.patch.object(netguard, "network_is_up", self.network_is_up),
            mock.patch.object(
                runner, "NetworkGuard",
                lambda: netguard.NetworkGuard(interval=0.01, log=lambda line: print(line, flush=True)),
            ),
        ]


HOSTS = [f"www.congress-{i}.de" for i in range(8)]
TICKETS = "www.eventim.de"


def _sites() -> list[SelectedSite]:
    sites = [
        SelectedSite(url=f"https://{host}/event", title=host, url_score=60.0 - i)
        for i, host in enumerate(HOSTS)
    ]
    sites.append(SelectedSite(url=f"https://{TICKETS}/e/1", title="Tickets", url_score=10.0))
    return sites


class _RunCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.out = self.tmp / "out"
        self.world = World()
        for patcher in self.world.patches(_sites()):
            patcher.start()
            self.addCleanup(patcher.stop)

    def start_run(self, workers: int = 1) -> None:
        """Discovery only, with a stamped latest_run.json like a real run."""
        base.run_quiet(base.make_settings(self.tmp, workers=workers, resume=False, run_mode="links_only"),
                       links_only=True)

    def crawl(self, workers: int = 1) -> str:
        self.world.fetched.clear()
        self.settings = base.make_settings(self.tmp, workers=workers, resume=True, run_mode="full")
        return base.run_quiet(self.settings)

    def done_hosts(self) -> set[str]:
        (log,) = self.out.glob("crawl_done_*.log")
        return {urlparse(line).netloc for line in log.read_text(encoding="utf-8").split()}

    def exported_hosts(self) -> set[str]:
        (workbook,) = self.out.glob("results_*.xlsx")
        return {urlparse(row["conference_url"]).netloc for row in read_workbook(workbook)[0]}

    def skip_reasons(self) -> list[str]:
        (log,) = self.out.glob("skip_log_*.jsonl")
        return [json.loads(line)["reason"] for line in log.read_text(encoding="utf-8").splitlines()]


class GuardRunTests(_RunCase):
    def _unreachable_then_retried(self, workers: int) -> None:
        broken = {HOSTS[1], HOSTS[4]}
        self.world.unreachable = set(broken)
        self.start_run(workers)
        output = self.crawl(workers)

        self.assertEqual(self.done_hosts() & broken, set())
        self.assertEqual(self.skip_reasons().count("unreachable"), 2)
        self.assertIn("2 site(s) could not be fetched and were left pending", output)
        self.assertNotIn("Network appears to be down", output)

        self.world.unreachable = set()
        self.crawl(workers)
        self.assertEqual(set(self.world.fetched), broken, "only the pending sites are fetched again")
        self.assertLessEqual(broken, self.done_hosts())
        self.assertLessEqual(broken, self.exported_hosts())

    def test_unreachable_sites_stay_pending(self) -> None:
        self._unreachable_then_retried(workers=1)

    def test_unreachable_sites_stay_pending_parallel(self) -> None:
        self._unreachable_then_retried(workers=4)

    def _outage(self, workers: int) -> None:
        self.start_run(workers)
        self.world.down, self.world.checks_until_up = True, 6
        output = self.crawl(workers)

        self.assertIn("Network appears to be down", output)
        self.assertEqual(output.count("Network appears to be down"), 1)
        self.assertIn("Network is back", output)
        self.assertNotIn("left pending", output)
        self.assertLessEqual(set(HOSTS), self.exported_hosts(), "nothing is lost to the outage")

    def test_outage_pauses_then_retries(self) -> None:
        self._outage(workers=1)

    def test_outage_pauses_then_retries_parallel(self) -> None:
        self._outage(workers=4)

    def test_gateway_fetch_error_is_not_an_empty_gateway(self) -> None:
        self.world.gateway_error = True
        self.start_run()
        self.crawl()
        self.assertNotIn(TICKETS, self.done_hosts())

    def test_empty_gateway_without_errors_is_done(self) -> None:
        self.world.gateway_empty = True
        self.start_run()
        self.crawl()
        self.assertIn(TICKETS, self.done_hosts())

    def test_connection_lost_half_way_is_not_a_presence_verdict(self) -> None:
        self.world.drop_during = {HOSTS[0]}
        self.start_run()
        # Still down when the verdict is checked, and for the retry's check too.
        answers = iter([False, False, True])
        with mock.patch.object(netguard, "network_is_up", lambda timeout=5.0: next(answers, True)):
            self.crawl()
        self.assertEqual(self.world.fetched.count(HOSTS[0]), 2, "retried once the network is back")

    def test_presence_verdict_stands_when_online(self) -> None:
        self.world.drop_during = {HOSTS[0]}
        self.start_run()
        self.crawl()
        self.assertIn(HOSTS[0], self.done_hosts())
        self.assertEqual(self.world.fetched.count(HOSTS[0]), 1)


class GuardStopTests(unittest.TestCase):
    def test_close_releases_a_waiting_worker(self) -> None:
        guard = netguard.NetworkGuard(check=lambda: False, interval=30, log=lambda line: None)
        answers: list[bool] = []
        worker = threading.Thread(target=lambda: answers.append(guard.wait_until_up()))
        worker.start()
        time.sleep(0.05)
        guard.close()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(answers, [False])


class RequeueTests(_RunCase):
    def _damaged_run(self) -> set[str]:
        """A finished run in which some sites were lost the old way."""
        lost = {HOSTS[2], HOSTS[3], HOSTS[5]}
        self.world.old_outage = set(lost)
        self.world.no_keyword = {HOSTS[6]}
        self.world.gateway_empty = True
        self.start_run()
        self.crawl()
        self.assertLessEqual(lost | {TICKETS}, self.done_hosts())
        self.world.old_outage = set()
        self.world.gateway_empty = False
        return lost

    def test_selects_only_sites_that_were_never_fetched(self) -> None:
        lost = self._damaged_run()
        plan = requeue.plan_requeue(self.settings)
        self.assertEqual({urlparse(key).netloc for key in plan.requeue}, lost | {TICKETS})
        self.assertEqual(plan.pending_before, 0)

    def test_planning_changes_nothing(self) -> None:
        self._damaged_run()
        before = {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}
        requeue.plan_requeue(self.settings)
        self.assertEqual({p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}, before)
        self.assertEqual([p for p in self.out.iterdir() if p.is_dir()], [])

    def test_apply_then_resume_crawls_exactly_those_and_keeps_old_results(self) -> None:
        lost = self._damaged_run()
        (workbook,) = self.out.glob("results_*.xlsx")
        old_rows = read_workbook(workbook)
        (done_log,) = self.out.glob("crawl_done_*.log")
        old_done = done_log.read_bytes()

        backup = requeue.apply_requeue(requeue.plan_requeue(self.settings))
        self.assertEqual((backup / done_log.name).read_bytes(), old_done)
        self.assertTrue((backup / workbook.name).exists())
        self.assertEqual(self.done_hosts() & (lost | {TICKETS}), set())
        again = requeue.plan_requeue(self.settings)  # running the tool twice is harmless
        self.assertEqual((again.requeue, again.pending_before), ({}, len(lost) + 1))

        self.crawl()
        self.assertEqual(
            set(self.world.fetched) - {"www.official-a.de", "www.official-b.de"}, lost | {TICKETS}
        )
        conferences, leads = read_workbook(workbook)
        for rows, before in ((conferences, old_rows[0]), (leads, old_rows[1])):
            for row in before:
                self.assertIn(row, rows)
        self.assertLessEqual(lost, self.exported_hosts())

    def test_done_list_is_found_behind_a_gap_in_checkpoint_parts(self) -> None:
        checkpoint = self.tmp / "checkpoint_x.json"
        checkpoint.write_text(json.dumps({"crawl_completed_urls": []}), encoding="utf-8")
        (self.tmp / "checkpoint_x_part9.json").write_text(
            json.dumps({"crawl_completed_urls": ["https://a.de/1", "https://b.de/2"]}), encoding="utf-8"
        )
        journal = requeue.journal_paths_for_checkpoint(checkpoint)
        done, source = requeue._read_done(checkpoint, journal, {})
        self.assertEqual(done, {"https://a.de/1", "https://b.de/2"})
        self.assertEqual(source, "checkpoint_x_part9.json")
        self.assertFalse(journal.done_log.exists())

    def test_refuses_when_the_done_list_is_incomplete(self) -> None:
        self._damaged_run()
        (done_log,) = self.out.glob("crawl_done_*.log")
        done_log.write_text(done_log.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
        with self.assertRaises(requeue.RequeueError):
            requeue.plan_requeue(self.settings)


if __name__ == "__main__":
    unittest.main()
