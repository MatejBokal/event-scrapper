"""Parallel listgen crawl: scheduler behaviour and 1-vs-N worker parity of run_bulk.

No network. Discovery, the crawl phase and gateway resolution are replaced by fakes; the
runner, journal, checkpoint, dedup index, domain memory, skip log and workbook writer are
the real ones.

    python scripts/test_parallel_crawl.py
    python scripts/test_parallel_crawl.py --dump out.json   # snapshot for comparing checkouts
"""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

from backend.models import (  # noqa: E402
    CrawledPage,
    LeadResult,
    PipelineResult,
    SearchHit,
    SelectedSite,
)

from listgen import runner  # noqa: E402
from listgen.export import read_workbook  # noqa: E402

FETCH_SECONDS = 0.12
OK_TEXT = "Berlin Healthcare Congress on 14 January 2027. Organizer office: {email}."
NO_DATE_TEXT = "Berlin Healthcare Congress. Organizer office: {email}."


# --------------------------------------------------------------------------- fakes
class Probe:
    """Counts concurrent fetches, overall and per host."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.per_host: dict[str, int] = {}
        self.max_per_host = 0
        self.fetched: list[str] = []
        self.threads: set[str] = set()

    def enter(self, url: str) -> None:
        host = urlparse(url).netloc
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.per_host[host] = self.per_host.get(host, 0) + 1
            self.max_per_host = max(self.max_per_host, self.per_host[host])
            self.fetched.append(url)
            self.threads.add(threading.current_thread().name)

    def leave(self, url: str) -> None:
        host = urlparse(url).netloc
        with self.lock:
            self.active -= 1
            self.per_host[host] -= 1


def _page(site: SelectedSite, text: str) -> CrawledPage:
    return CrawledPage(
        url=f"{site.url.rstrip('/')}/contact",
        title=f"Berlin Congress {urlparse(site.url).netloc}",
        page_type="contact",
        extracted_text=text,
        conference_url=site.url,
        html="",
    )


def make_fakes(probe: Probe, sites: list[SelectedSite]):
    def fake_run_discovery(params, on_progress=None):
        result = PipelineResult(params=params)
        result.selected_sites = list(sites)
        result.search_hits = [
            SearchHit(title=s.title, url=s.url, snippet="", source_query="q", rank=i + 1, url_score=s.url_score)
            for i, s in enumerate(sites)
        ]
        return result

    def fake_run_crawl_phase(crawl_targets, params, on_progress=None):
        result = PipelineResult(params=params)
        for site in crawl_targets:
            probe.enter(site.url)
            try:
                time.sleep(FETCH_SECONDS)
                host = urlparse(site.url).netloc
                email = f"info@{host.removeprefix('www.')}"
                if "nopages" in site.url:
                    result.errors.append(f"blocked: {site.url}")
                    continue
                if "keyword" in site.url:
                    if on_progress:
                        on_progress(
                            "keyword_rejected",
                            {"message": f"Skipped {site.url}: no_keyword", "url": site.url,
                             "reason": "no_keyword", "decision": "dont_crawl"},
                        )
                    continue
                page = _page(site, (NO_DATE_TEXT if "nodate" in site.url else OK_TEXT).format(email=email))
                result.crawled_pages.append(page)
                if "nodate" in site.url:
                    continue
                result.contacts.append(SimpleNamespace(source_url=page.url))
                result.leads.append(
                    LeadResult(
                        conference_name=page.title, conference_url=site.url, event_date=None, location=None,
                        field=params.field, region=params.region, organizer_name="Org Office",
                        organizer_email=email, organizer_role="Organizer", contact_quality="named",
                        source_url=page.url, evidence_snippet="Organizer office", confidence=80,
                        language="en",
                    )
                )
            finally:
                probe.leave(site.url)
        return result

    def fake_resolve_gateway_site(site, params):
        probe.enter(site.url)
        try:
            time.sleep(FETCH_SECONDS / 2)
        finally:
            probe.leave(site.url)
        if site.url.endswith("/boom"):
            raise RuntimeError("gateway down")
        if site.url.endswith("/none"):
            return [], []
        return [
            SelectedSite(url="https://www.official-a.de/event", title="Official A", url_score=40.0),
            SelectedSite(url="https://www.official-b.de/event", title="Official B", url_score=39.0),
        ], []

    return fake_run_discovery, fake_run_crawl_phase, fake_resolve_gateway_site


def default_sites() -> list[SelectedSite]:
    sites = [
        SelectedSite(url=f"https://www.berlin-congress-{i}.de/event", title=f"Congress {i}", url_score=60.0 - i)
        for i in range(10)
    ]
    sites += [
        SelectedSite(url="https://www.nopages-1.de/event", title="Blocked 1", url_score=30.0),
        SelectedSite(url="https://www.nopages-2.de/event", title="Blocked 2", url_score=29.0),
        SelectedSite(url="https://www.nodate-1.de/event", title="No date 1", url_score=28.0),
        SelectedSite(url="https://www.nodate-2.de/event", title="No date 2", url_score=27.0),
        SelectedSite(url="https://www.keyword-1.de/event", title="No keyword", url_score=26.0),
        # One URL per host reaches the queue, so each gateway outcome needs its own ticket vendor.
        SelectedSite(url="https://www.eventim.de/e/ok", title="Tickets ok", url_score=25.0),
        SelectedSite(url="https://www.ticketmaster.de/e/none", title="Tickets none", url_score=24.0),
        SelectedSite(url="https://www.oeticket.com/e/boom", title="Tickets boom", url_score=23.0),
    ]
    return sites


def same_host_sites() -> list[SelectedSite]:
    return [
        SelectedSite(url="https://www.samehost.de/a", title="Same host A", url_score=50.0),
        SelectedSite(url="https://www.samehost.de/b", title="Same host B", url_score=49.0),
        SelectedSite(url="https://www.samehost.de/c", title="Same host C", url_score=48.0),
        SelectedSite(url="https://www.other-1.de/event", title="Other 1", url_score=47.0),
        SelectedSite(url="https://www.other-2.de/event", title="Other 2", url_score=46.0),
    ]


# --------------------------------------------------------------------------- runs
def make_settings(tmp: Path, *, workers: int, resume: bool, run_mode: str, one_url_per_domain: bool = True):
    out = tmp / "out"
    return {
        "countries": ["Germany"],
        "cities": ["Berlin"],
        "fields": ["Healthcare"],
        "months": ["2027-01"],
        "months_mode": "per_task",
        "run_mode": run_mode,
        "max_conferences_per_run": 0,
        "contact_type": "any",
        "resume": resume,
        "use_prior_results": False,
        "crawl": {
            "workers": workers,
            "one_url_per_domain": one_url_per_domain,
            "domain_denylist_file": str(out / "domain_denylist.json"),
        },
        "output": {
            "file": str(out / "results.xlsx"),
            "checkpoint": str(out / "checkpoint.json"),
            "links_file": str(out / "links.csv"),
            "links_deduped_file": str(out / "links_deduped.csv"),
            "latest_run_file": str(out / "latest_run.json"),
            "skip_log_file": str(out / "skip_log.jsonl"),
            "workbook_save_every": 3,
        },
    }


def run_quiet(settings: dict, **kwargs) -> str:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        runner.run_bulk(settings, **kwargs)
    return buffer.getvalue()


def _skip_counts(path: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            key = f"{row['stage']}/{row['reason']}"
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def snapshot(settings: dict) -> dict:
    """Order-independent summary of everything a run wrote."""
    out = Path(settings["output"]["file"]).parent
    results = Path(settings["output"]["file"])
    latest = out / "latest_run.json"
    if latest.exists():
        record = json.loads(latest.read_text(encoding="utf-8"))
        results = Path(record["output"])
    conferences, leads = read_workbook(results)
    skip_files = sorted(out.glob("skip_log*.jsonl"))
    denylist = out / "domain_denylist.json"
    done_logs = sorted(out.glob("crawl_done*.log"))
    return {
        "conferences": sorted(json.dumps(r, sort_keys=True, default=str) for r in conferences),
        "leads": sorted(json.dumps(r, sort_keys=True, default=str) for r in leads),
        "skips": _skip_counts(skip_files[0]) if skip_files else {},
        "denylist": json.loads(denylist.read_text(encoding="utf-8")) if denylist.exists() else None,
        "done_keys": sorted(done_logs[0].read_text(encoding="utf-8").split()) if done_logs else None,
    }


def run_scenario(name: str, *, workers: int, sites: list[SelectedSite] | None = None):
    """Returns (snapshot, probe, output). Each call uses its own temp dir."""
    probe = Probe()
    discovery, crawl_phase, gateway = make_fakes(probe, sites if sites is not None else default_sites())
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        with mock.patch.object(runner, "run_discovery", discovery), \
             mock.patch.object(runner, "run_crawl_phase", crawl_phase), \
             mock.patch.object(runner, "resolve_gateway_site", gateway):
            if name == "journal":
                # Discovery only, then resume: the crawl runs in journal mode like a real
                # multi-day run that was stopped and restarted.
                run_quiet(make_settings(tmp, workers=workers, resume=True, run_mode="links_only"), links_only=True)
                settings = make_settings(tmp, workers=workers, resume=True, run_mode="full")
                output = run_quiet(settings)
            elif name == "fresh":
                settings = make_settings(tmp, workers=workers, resume=False, run_mode="full")
                output = run_quiet(settings)
            elif name == "same_host":
                settings = make_settings(tmp, workers=workers, resume=False, run_mode="full", one_url_per_domain=False)
                output = run_quiet(settings)
            else:
                raise ValueError(name)
        return snapshot(settings), probe, output


# --------------------------------------------------------------------------- tests
class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        from listgen.parallel import run_pipelined

        self.run = run_pipelined
        self.main = threading.current_thread()

    def test_serial_runs_inline_in_order(self) -> None:
        events: list[tuple[str, int]] = []

        def prepare(item):
            return None if item == 3 else item

        def work(job):
            self.assertIs(threading.current_thread(), self.main)
            return job * 10

        def finish(job, outcome):
            events.append(("finish", outcome))

        self.run(range(1, 6), prepare=prepare, work=work, finish=finish, workers=1)
        self.assertEqual(events, [("finish", 10), ("finish", 20), ("finish", 40), ("finish", 50)])

    def test_parallel_work_off_thread_state_on_main_thread(self) -> None:
        gauge = {"active": 0, "max": 0}
        lock = threading.Lock()
        seen_finish: list[int] = []

        def prepare(item):
            self.assertIs(threading.current_thread(), self.main)
            return item

        def work(job):
            self.assertIsNot(threading.current_thread(), self.main)
            with lock:
                gauge["active"] += 1
                gauge["max"] = max(gauge["max"], gauge["active"])
            time.sleep(0.05)
            with lock:
                gauge["active"] -= 1
            return job

        def finish(job, outcome):
            self.assertIs(threading.current_thread(), self.main)
            seen_finish.append(outcome)

        self.run(range(20), prepare=prepare, work=work, finish=finish, workers=4)
        self.assertEqual(sorted(seen_finish), list(range(20)))
        self.assertTrue(2 <= gauge["max"] <= 4, gauge)

    def test_same_group_never_in_flight_together_and_prepared_after_finish(self) -> None:
        events: list[str] = []
        lock = threading.Lock()
        active: dict[str, int] = {}
        worst = {"n": 0}
        items = [("a", 1), ("a", 2), ("b", 1), ("a", 3), ("c", 1), ("b", 2)]

        def prepare(item):
            events.append(f"prepare {item[0]}{item[1]}")
            return item

        def work(job):
            group = job[0]
            with lock:
                active[group] = active.get(group, 0) + 1
                worst["n"] = max(worst["n"], active[group])
            time.sleep(0.05)
            with lock:
                active[group] -= 1
            return job

        def finish(job, outcome):
            events.append(f"finish {job[0]}{job[1]}")

        self.run(items, prepare=prepare, work=work, finish=finish, workers=4, group_of=lambda item: item[0])
        self.assertEqual(worst["n"], 1)
        for group in "abc":
            order = [e for e in events if e.endswith(tuple(f"{group}{n}" for n in (1, 2, 3)))]
            # Strict alternation: the next item of a group is prepared only after the previous finished.
            for earlier, later in zip(order[::2], order[1::2]):
                self.assertTrue(earlier.startswith("prepare") and later.startswith("finish"), order)
        self.assertEqual(sum(e.startswith("finish") for e in events), len(items))

    def test_worker_exception_propagates_and_in_flight_is_not_finished(self) -> None:
        finished: list[int] = []
        logs: list[str] = []

        def work(job):
            if job == 2:
                raise RuntimeError("boom")
            time.sleep(0.3 if job > 2 else 0.01)
            return job

        with self.assertRaisesRegex(RuntimeError, "boom"):
            self.run(range(8), prepare=lambda i: i, work=work, finish=lambda j, o: finished.append(o),
                     workers=3, log=logs.append)
        self.assertNotIn(2, finished)
        self.assertTrue(any("still in flight" in line for line in logs), logs)

    def test_keyboard_interrupt_in_finish_stops_cleanly(self) -> None:
        logs: list[str] = []
        finished: list[int] = []

        def finish(job, outcome):
            finished.append(outcome)
            if len(finished) == 2:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run(range(30), prepare=lambda i: i, work=lambda j: (time.sleep(0.02), j)[1], finish=finish,
                     workers=4, log=logs.append)
        self.assertEqual(len(finished), 2)

    def test_empty_and_all_skipped(self) -> None:
        self.run([], prepare=lambda i: i, work=lambda j: j, finish=lambda j, o: None, workers=4)
        self.run(range(5), prepare=lambda i: None, work=lambda j: 1 / 0, finish=lambda j, o: None, workers=4)


class ConfigTests(unittest.TestCase):
    def test_workers_default_and_bounds(self) -> None:
        self.assertEqual(runner._crawl_workers({}), 1)
        self.assertEqual(runner._crawl_workers({"crawl": {"workers": 4}}), 4)
        self.assertEqual(runner._crawl_workers({"crawl": {"workers": "3"}}), 3)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(runner._crawl_workers({"crawl": {"workers": 99}}), 8)
        for bad in (0, -1, "many", None):
            with self.assertRaises(ValueError):
                runner._crawl_workers({"crawl": {"workers": bad}})

    def test_cli_flag_overrides_settings_and_is_not_a_settings_path(self) -> None:
        for argv in (["--crawl-workers", "4"], ["--crawl-workers=4"], ["x.json", "--crawl-workers", "4"]):
            settings = {"crawl": {"workers": 1}}
            runner._apply_cli_overrides(settings, argv)
            self.assertEqual(runner._crawl_workers(settings), 4, argv)
        path, _ = runner._parse_settings_path(["--crawl-workers", "4", "custom.json"])
        self.assertEqual(path.name, "custom.json")
        settings = {}
        runner._apply_cli_overrides(settings, [])
        self.assertEqual(settings, {})


class ExtractTextThreadSafetyTests(unittest.TestCase):
    def test_trafilatura_never_runs_in_two_threads_at_once(self) -> None:
        """trafilatura shares one lxml parser; concurrent use crashed the interpreter (access violation)."""
        from backend import crawler

        state = {"active": 0, "max": 0}
        guard = threading.Lock()

        def fake_extract(html, **_kwargs):
            with guard:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.02)
            with guard:
                state["active"] -= 1
            return "Berlin Healthcare Congress. " * 40

        with mock.patch.object(crawler.trafilatura, "extract", fake_extract):
            threads = [threading.Thread(target=crawler._extract_text, args=("<html></html>",)) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(state["max"], 1, "trafilatura.extract ran in more than one thread at once")


class RunBulkParityTests(unittest.TestCase):
    def _compare(self, name: str, sites=None) -> None:
        serial, serial_probe, _ = run_scenario(name, workers=1, sites=sites)
        parallel, parallel_probe, parallel_output = run_scenario(name, workers=4, sites=sites)

        self.assertGreater(len(serial["conferences"]), 0, "scenario produced no rows")
        self.assertEqual(serial["conferences"], parallel["conferences"])
        self.assertEqual(serial["leads"], parallel["leads"])
        self.assertEqual(serial["skips"], parallel["skips"])
        self.assertEqual(serial["denylist"], parallel["denylist"])
        self.assertEqual(serial["done_keys"], parallel["done_keys"])
        self.assertEqual(sorted(serial_probe.fetched), sorted(parallel_probe.fetched))

        self.assertEqual(serial_probe.max_active, 1)
        self.assertTrue(2 <= parallel_probe.max_active <= 4, parallel_probe.max_active)
        self.assertEqual(parallel_probe.max_per_host, 1, "two fetches hit the same host at once")
        self.assertIn("Crawl workers: 4", parallel_output)
        self.assertNotIn("MainThread", parallel_probe.threads)

    def test_journal_resume_mode_matches_serial(self) -> None:
        self._compare("journal")

    def test_fresh_run_matches_serial(self) -> None:
        self._compare("fresh")

    def test_same_host_targets_match_serial_and_never_overlap(self) -> None:
        self._compare("same_host", sites=same_host_sites())

    def test_expected_outcomes_in_default_scenario(self) -> None:
        snap, _probe, output = run_scenario("fresh", workers=1)
        leads = [json.loads(row) for row in snap["leads"]]
        emails = {row["organizer_email"] for row in leads}
        self.assertTrue({f"info@berlin-congress-{i}.de" for i in range(10)} <= emails)
        self.assertTrue({"info@official-a.de", "info@official-b.de"} <= emails)  # via the gateway
        self.assertFalse(any("nodate" in e or "nopages" in e or "keyword" in e for e in emails))
        self.assertEqual(snap["skips"].get("keyword_gate/no_keyword"), 1)
        self.assertEqual(snap["skips"].get("presence_gate/missing_date_and_city") or snap["skips"].get("presence_gate/missing_date"), 2)
        self.assertIn("gateway resolution failed", output)
        self.assertIn("no official URL found", output)

    def test_parallel_console_keeps_each_site_under_its_own_header(self) -> None:
        """With 4 workers a site's lines are printed together with its '[crawl i/N]' line."""
        _snap, _probe, output = run_scenario("fresh", workers=4)
        header_re = re.compile(r"^\[crawl (\d+)/\d+\] (https://\S+)")  # plain (non-gateway, non-skipped) sites
        any_header = re.compile(r"^\[crawl (\d+)/\d+\]")
        lines = output.splitlines()

        # Sites are reported as they finish (a slow site must not hold back the rest), so the
        # numbers need not ascend; each fetched site must be reported exactly once.
        numbers = [
            int(m.group(1))
            for line in lines
            if (m := any_header.match(line)) and " skip " not in line
        ]
        self.assertEqual(len(numbers), len(set(numbers)), "a site was reported twice")

        checked_lines = 0
        current_url = None
        for line in lines:
            if any_header.match(line):
                match = header_re.match(line)
                current_url = match.group(2) if match else None
            elif current_url and "https://" in line:
                self.assertIn(current_url, line, f"line under another site's header: {line!r}")
                checked_lines += 1
        self.assertGreater(checked_lines, 0)


if __name__ == "__main__":
    if "--dump" in sys.argv:
        target = Path(sys.argv[sys.argv.index("--dump") + 1])
        dump = {}
        for scenario, sites in (("journal", None), ("fresh", None), ("same_host", same_host_sites())):
            snap, _probe, _out = run_scenario(scenario, workers=1, sites=sites)
            dump[scenario] = snap
        target.write_text(json.dumps(dump, indent=1, sort_keys=True), encoding="utf-8")
        print(f"wrote {target}")
    else:
        unittest.main(verbosity=2)
