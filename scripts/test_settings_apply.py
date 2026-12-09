"""Every tunable in listgen/settings.json must reach the code that uses it.

Until this was fixed, `search.results_per_query`, `search.max_queries`, `crawl.max_pages_per_site`,
`crawl.listing_max_per_run` and `crawl.site_timeout_seconds` were silently ignored: the backend
modules had copied the defaults with `from backend.config import NAME` before the settings were
applied. Importing `listgen.runner` first, as `python -m listgen` does, reproduces that order.
No network.

    python scripts/test_settings_apply.py
"""

from __future__ import annotations

import copy
import os
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

import listgen.runner  # noqa: E402,F401  (imports backend.* by name first, like the real entry point)
from backend import config, crawler, extractor, listing_discovery, query_builder, search_ddg  # noqa: E402
from backend.event_keywords import event_keywords_for_profile  # noqa: E402
from backend.models import SearchParams, SelectedSite  # noqa: E402
from backend.regions import get_region_profile  # noqa: E402
from listgen import settings_loader  # noqa: E402

_CONFIG_NAMES = (
    "MAX_QUERIES",
    "RESULTS_PER_QUERY",
    "REQUEST_DELAY_SECONDS",
    "MAX_PAGES_PER_SITE",
    "MAX_CRAWL_DEPTH",
    "LISTING_MAX_PER_RUN",
    "SITE_CRAWL_TIMEOUT_SECONDS",
)
_QB_NAMES = (
    "MONTH_QUERY_SAMPLE_SIZE",
    "MONTH_QUERY_SLOTS",
    "EXHAUSTIVE_QUERIES",
    "INCLUDE_ORGANIZER_QUERIES",
)


class SettingsReachTheCode(unittest.TestCase):
    def setUp(self) -> None:
        self._config = {name: getattr(config, name) for name in _CONFIG_NAMES}
        self._qb = {name: getattr(query_builder, name) for name in _QB_NAMES}
        self._extras = dict(query_builder.EXTRA_EVENT_SYNONYMS)
        self._override = config._LLM_EXTRACTION_OVERRIDE
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for name, value in self._config.items():
            setattr(config, name, value)
        for name, value in self._qb.items():
            setattr(query_builder, name, value)
        query_builder.EXTRA_EVENT_SYNONYMS.clear()
        query_builder.EXTRA_EVENT_SYNONYMS.update(self._extras)
        config.set_llm_extraction_override(self._override)

    def _apply(self, **sections: dict) -> dict:
        settings = copy.deepcopy(settings_loader.load_settings())
        for section, values in sections.items():
            settings.setdefault(section, {}).update(values)
        settings_loader.apply_settings(settings)
        return settings

    # --- the class of bug itself -------------------------------------------------------

    def test_no_module_copies_a_value_that_settings_override(self) -> None:
        source = Path(settings_loader.__file__).read_text(encoding="utf-8")
        overridden = set(re.findall(r"config\.([A-Z][A-Z_]+)\s*=", source))
        self.assertTrue(overridden, "found no overrides in apply_settings; update this test")

        copied: list[str] = []
        for path in sorted((ROOT / "poc" / "backend").glob("*.py")):
            if path.name == "config.py":
                continue
            text = path.read_text(encoding="utf-8")
            for block in re.findall(r"from backend\.config import\s*(\([^)]*\)|[^\n]*)", text):
                for name in re.findall(r"[A-Z][A-Z_]+", block):
                    if name in overridden:
                        copied.append(f"{path.name}: {name}")
        self.assertEqual(copied, [], "read these as config.NAME at the point of use")

    # --- search ------------------------------------------------------------------------

    def test_max_queries_caps_the_queries_built(self) -> None:
        params = SearchParams(
            field="Healthcare",
            region="Germany",
            selected_months=("2027-01", "2027-02", "2027-03"),
            target_city="Berlin",
        )
        self._apply(search={"query_mode": "exhaustive", "max_queries": 7})
        self.assertEqual(len(query_builder.build_queries(params)), 7)

        self._apply(search={"query_mode": "exhaustive", "max_queries": 0})
        self.assertGreater(len(query_builder.build_queries(params)), 30)

    def test_results_per_query_is_what_the_search_asks_for(self) -> None:
        self._apply(search={"results_per_query": 37})
        asked: list[int] = []

        class FakeDdgs:
            def text(self, query, *, max_results, backend, region):
                asked.append(max_results)
                return []

        search_ddg._run_search(FakeDdgs(), "q", "de-de", "duckduckgo")
        self.assertEqual(asked, [37])

    def test_request_delay_is_what_the_search_waits(self) -> None:
        self._apply(search={"request_delay_seconds": 4.25})
        waits: list[float] = []

        class FakeDdgs:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def text(self, *args, **kwargs):
                return []

        with mock.patch.object(search_ddg, "_get_ddgs", return_value=lambda timeout: FakeDdgs()), \
             mock.patch.object(search_ddg.time, "sleep", side_effect=waits.append):
            search_ddg.search_queries(["a", "b"], SearchParams(field="x", region="Germany", selected_months=()))
        self.assertEqual(waits, [4.25])

    # --- crawl -------------------------------------------------------------------------

    def _crawl(self, **crawl_settings: int) -> tuple[list, list[float]]:
        self._apply(crawl=crawl_settings)
        sleeps: list[float] = []
        page = "<html><title>t</title>" + "x" * 300 + "</html>"
        with mock.patch.object(crawler, "_load_robots", return_value=None), \
             mock.patch.object(crawler, "_fetch_page_html", side_effect=lambda url, *a: (url, page)), \
             mock.patch.object(crawler, "_extract_text", return_value="x" * 300), \
             mock.patch.object(crawler, "_discover_links",
                               side_effect=lambda html, url: [f"{url.rstrip('/')}/p{i}" for i in range(5)]), \
             mock.patch.object(crawler.time, "sleep", side_effect=sleeps.append):
            result = crawler._crawl_site_impl(SelectedSite(url="https://example.org/", title="t", url_score=1.0))
        return result.pages, sleeps

    def test_max_pages_per_site_limits_the_crawl(self) -> None:
        pages, _ = self._crawl(max_pages_per_site=4, max_crawl_depth=3)
        self.assertEqual(len(pages), 4)
        pages, _ = self._crawl(max_pages_per_site=9, max_crawl_depth=3)
        self.assertEqual(len(pages), 9)

    def test_max_crawl_depth_limits_how_far_links_are_followed(self) -> None:
        pages, _ = self._crawl(max_pages_per_site=50, max_crawl_depth=1)
        self.assertEqual(len(pages), 1 + 5)  # start page plus its five links, none of theirs

    def test_listing_max_per_run_limits_listing_pages_followed(self) -> None:
        self._apply(crawl={"listing_max_per_run": 4})
        followed: list[str] = []

        def resolve(gateway, params, playwright=None):
            followed.append(gateway.url)
            return [], []

        sites = [SelectedSite(url=f"https://gateway{i}.example/e", title="g", url_score=1.0) for i in range(9)]
        with mock.patch.object(listing_discovery, "is_gateway_domain", return_value=True), \
             mock.patch.object(listing_discovery, "_open_playwright_session", return_value=None), \
             mock.patch.object(listing_discovery, "resolve_gateway_site", side_effect=resolve):
            params = SearchParams(field="x", region="Germany", selected_months=())
            listing_discovery.expand_sites_via_listings(sites, params)
        self.assertEqual(len(followed), 4)

    def test_site_timeout_is_the_one_in_settings(self) -> None:
        self._apply(crawl={"site_timeout_seconds": 77})

        class Hung:
            def result(self, timeout):
                raise crawler.concurrent.futures.TimeoutError()

        class FakeExecutor:
            def __init__(self, *a, **k):
                pass

            def submit(self, *a, **k):
                return Hung()

            def shutdown(self, **k):
                pass

        with mock.patch.object(crawler.concurrent.futures, "ThreadPoolExecutor", FakeExecutor):
            result = crawler.crawl_site(SelectedSite(url="https://example.org/", title="t", url_score=1.0))
        self.assertIn("77s", result.error_message)

    # --- other switches that were copied the same way ------------------------------------

    def test_use_llm_false_switches_the_extractor_off_even_with_a_key(self) -> None:
        with mock.patch.dict(os.environ, {"PERPLEXITY_API_KEY": "test-key"}):
            self._apply(extraction={"use_llm": False})
            self.assertFalse(extractor.is_llm_extraction_enabled())
            self.assertFalse(config.is_llm_extraction_enabled())

            os.environ.pop("EXTRACTION_USE_LLM", None)
            self._apply(extraction={"use_llm": True})
            self.assertTrue(extractor.is_llm_extraction_enabled())

    def test_extra_event_synonyms_reach_the_keyword_gate(self) -> None:
        profile = get_region_profile("Germany", "")
        before = event_keywords_for_profile(profile)
        self.assertNotIn("zzzfachtreffen", before)

        self._apply(search={"extra_event_synonyms": {"de": ["Zzzfachtreffen"]}})
        self.assertIn("zzzfachtreffen", event_keywords_for_profile(profile))

        self._apply(search={"extra_event_synonyms": {}})
        self.assertNotIn("zzzfachtreffen", event_keywords_for_profile(profile))


if __name__ == "__main__":
    unittest.main(verbosity=2)
