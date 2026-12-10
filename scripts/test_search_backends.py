"""A search engine that hangs or fails must not slow every query down.

Measured on the user's network: DuckDuckGo hangs on connect for ~21 s, and the old code asked all
engines through ddgs's aggregated mode and waited for the slowest, so every query cost ~22 s and one
discovery task (64 queries) ~24 min. These tests pin the replacement: engines are asked in
parallel, a dead one is abandoned at the timeout and then paused, and it is retried later.
No network (a fake ddgs is injected).

    python scripts/test_search_backends.py
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

import listgen.runner  # noqa: E402,F401  (same import order as the real entry point)
from backend import config, search_ddg  # noqa: E402
from backend.models import SearchParams  # noqa: E402

_NAMES = (
    "SEARCH_BACKENDS",
    "SEARCH_TIMEOUT_SECONDS",
    "SEARCH_BACKEND_ERROR_THRESHOLD",
    "SEARCH_BACKEND_EMPTY_THRESHOLD",
    "SEARCH_BACKEND_COOLDOWN_SECONDS",
    "SEARCH_BACKEND_COOLDOWN_MAX_SECONDS",
    "REQUEST_DELAY_SECONDS",
    "RESULTS_PER_QUERY",
)


def _item(url: str) -> dict:
    return {"href": url, "title": f"t {url}", "body": f"b {url}"}


class FakeSearch:
    """Behaviour per engine: ("hits", [urls]) | ("empty",) | ("error", msg) | ("hang", seconds) |
    ("timeout_as_empty", seconds)."""

    def __init__(self, behaviour: dict[str, tuple]) -> None:
        self.behaviour = behaviour
        self.calls: list[str] = []
        self.backends_sent: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, timeout):  # stands in for the DDGS class
        outer = self

        class Client:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def text(self, query, *, max_results, backend, region):
                with outer._lock:
                    outer.calls.append(backend)
                    outer.backends_sent.append(backend)
                action = outer.behaviour[backend]
                if action[0] == "hits":
                    return [_item(u) for u in action[1]]
                if action[0] == "empty":
                    raise RuntimeError("No results found.")
                if action[0] == "error":
                    raise ConnectionError(action[1])
                if action[0] == "hang":
                    time.sleep(action[1])
                    raise TimeoutError("timed out")
                if action[0] == "timeout_as_empty":
                    # what ddgs really does when a request times out while others finished
                    time.sleep(action[1])
                    raise RuntimeError("No results found.")
                raise AssertionError(action)

        return Client()

    def count(self, backend: str) -> int:
        return self.calls.count(backend)


class SearchBackends(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {name: getattr(config, name) for name in _NAMES}
        self.addCleanup(self._restore)
        config.SEARCH_BACKENDS = ["dead", "slow", "good", "also_good", "mute"]
        config.SEARCH_TIMEOUT_SECONDS = 0.3
        config.SEARCH_BACKEND_ERROR_THRESHOLD = 3
        config.SEARCH_BACKEND_EMPTY_THRESHOLD = 4
        config.SEARCH_BACKEND_COOLDOWN_SECONDS = 300
        config.SEARCH_BACKEND_COOLDOWN_MAX_SECONDS = 3600
        config.REQUEST_DELAY_SECONDS = 0
        search_ddg.reset_backend_health()
        patcher = mock.patch.object(search_ddg, "_DEADLINE_SLACK_SECONDS", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(search_ddg.reset_backend_health)
        # every configured name counts as an enabled engine
        enabled = mock.patch.dict("ddgs.engines.ENGINES", {"text": {n: object for n in config.SEARCH_BACKENDS}})
        enabled.start()
        self.addCleanup(enabled.stop)

    def _restore(self) -> None:
        for name, value in self._saved.items():
            setattr(config, name, value)

    def _run(self, fake: FakeSearch, queries: list[str]):
        params = SearchParams(field="x", region="Germany", selected_months=())
        with mock.patch.object(search_ddg, "_get_ddgs", return_value=fake):
            return search_ddg.search_queries(queries, params)

    @staticmethod
    def _healthy_behaviour(**overrides) -> dict[str, tuple]:
        behaviour = {
            "dead": ("error", "ConnectTimeout"),
            "slow": ("hang", 1),
            "good": ("hits", ["https://a.example/1", "https://a.example/2"]),
            "also_good": ("hits", ["https://b.example/1", "https://a.example/1/"]),
            "mute": ("empty",),
        }
        behaviour.update(overrides)
        return behaviour

    # --- speed -------------------------------------------------------------------------

    def test_a_query_does_not_wait_for_a_hanging_engine_beyond_the_deadline(self) -> None:
        fake = FakeSearch(self._healthy_behaviour())
        started = time.perf_counter()
        hits, errors = self._run(fake, ["q"])
        elapsed = time.perf_counter() - started
        self.assertEqual(errors, [])
        self.assertTrue(hits)
        # deadline = timeout 0.3 + slack 0.2; the "slow" engine needs 1 s
        self.assertLess(elapsed, 1.5)

    def test_engines_are_asked_in_parallel(self) -> None:
        fake = FakeSearch(self._healthy_behaviour(dead=("hang", 0.2), slow=("hang", 0.2), mute=("hang", 0.2)))
        started = time.perf_counter()
        self._run(fake, ["q"])
        # three 0.2 s hangs side by side (0.2 s), not one after the other (0.6 s)
        self.assertLess(time.perf_counter() - started, 0.45)

    def test_after_the_pause_starts_queries_no_longer_wait_for_the_dead_engine(self) -> None:
        fake = FakeSearch(self._healthy_behaviour(slow=("error", "boom")))
        self._run(fake, ["q1", "q2", "q3"])  # dead + slow reach the error threshold
        self.assertEqual(fake.count("dead"), 3)
        started = time.perf_counter()
        self._run(fake, ["q4", "q5", "q6", "q7"])
        self.assertLess(time.perf_counter() - started, 0.2)
        self.assertEqual(fake.count("dead"), 3, "a paused engine must not be asked again")
        self.assertEqual(fake.count("slow"), 3)

    # --- results -----------------------------------------------------------------------

    def test_results_of_all_working_engines_are_merged_without_repeats(self) -> None:
        fake = FakeSearch(self._healthy_behaviour())
        hits, errors = self._run(fake, ["q"])
        self.assertEqual(errors, [])
        # a.example/1 is returned by two engines (once with a trailing slash) -> kept once
        self.assertEqual(
            sorted(h.url for h in hits),
            ["https://a.example/1", "https://a.example/2", "https://b.example/1"],
        )
        self.assertEqual([h.rank for h in hits], [1, 2, 3])
        self.assertTrue(all(h.source_query == "q" for h in hits))

    def test_each_engines_best_result_comes_first(self) -> None:
        fake = FakeSearch(self._healthy_behaviour())
        hits, _ = self._run(fake, ["q"])
        firsts = {hits[0].url, hits[1].url}
        self.assertEqual(firsts, {"https://a.example/1", "https://b.example/1"})

    def test_a_query_nobody_answers_is_reported_as_an_error_and_the_run_goes_on(self) -> None:
        fake = FakeSearch({n: ("error", "ConnectTimeout") for n in config.SEARCH_BACKENDS})
        hits, errors = self._run(fake, ["q1", "q2"])
        self.assertEqual(hits, [])
        self.assertEqual(len(errors), 2)
        self.assertIn("q1", errors[0])
        self.assertIn("ConnectionError", errors[0])

    def test_all_empty_is_reported_as_no_results(self) -> None:
        fake = FakeSearch({n: ("empty",) for n in config.SEARCH_BACKENDS})
        hits, errors = self._run(fake, ["q"])
        self.assertEqual(hits, [])
        self.assertIn("No results found", errors[0])

    # --- the pause ---------------------------------------------------------------------

    def test_an_engine_is_paused_after_consecutive_errors_not_before(self) -> None:
        fake = FakeSearch(self._healthy_behaviour())
        self._run(fake, ["q1", "q2"])
        self.assertEqual(search_ddg.backend_health_snapshot()["dead"]["paused_for"], 0)
        self._run(fake, ["q3"])
        self.assertGreater(search_ddg.backend_health_snapshot()["dead"]["paused_for"], 250)

    def test_a_good_answer_resets_the_error_count(self) -> None:
        behaviour = self._healthy_behaviour(dead=("error", "x"))
        fake = FakeSearch(behaviour)
        self._run(fake, ["q1", "q2"])
        behaviour["dead"] = ("hits", ["https://c.example/1"])
        self._run(fake, ["q3"])
        behaviour["dead"] = ("error", "x")
        self._run(fake, ["q4", "q5"])  # two errors since the good answer: still asked
        self.assertEqual(search_ddg.backend_health_snapshot()["dead"]["paused_for"], 0)

    def test_a_timeout_that_ddgs_reports_as_no_results_still_counts_as_an_error(self) -> None:
        # Measured: DuckDuckGo hanging on connect comes back from ddgs as "No results found." after
        # the full timeout. Counted as a plain empty answer it would take 4 slow queries to pause.
        config.SEARCH_BACKEND_EMPTY_THRESHOLD = 50
        fake = FakeSearch(self._healthy_behaviour(dead=("timeout_as_empty", 0.3)))
        self._run(fake, ["q1", "q2"])
        self.assertEqual(search_ddg.backend_health_snapshot()["dead"]["paused_for"], 0)
        self._run(fake, ["q3"])
        self.assertGreater(search_ddg.backend_health_snapshot()["dead"]["paused_for"], 250)

    def test_a_quick_no_results_is_not_mistaken_for_a_timeout(self) -> None:
        config.SEARCH_BACKEND_EMPTY_THRESHOLD = 50
        fake = FakeSearch(self._healthy_behaviour(dead=("empty",)))
        self._run(fake, ["q1", "q2", "q3", "q4"])
        self.assertEqual(search_ddg.backend_health_snapshot()["dead"]["paused_for"], 0)

    def test_empty_answers_pause_an_engine_only_after_the_higher_threshold(self) -> None:
        fake = FakeSearch(self._healthy_behaviour())
        self._run(fake, ["q1", "q2", "q3"])
        self.assertEqual(search_ddg.backend_health_snapshot()["mute"]["paused_for"], 0)
        self._run(fake, ["q4"])
        self.assertGreater(search_ddg.backend_health_snapshot()["mute"]["paused_for"], 250)

    def test_after_the_pause_one_failure_pauses_again_for_longer(self) -> None:
        fake = FakeSearch(self._healthy_behaviour())
        self._run(fake, ["q1", "q2", "q3"])
        first = search_ddg.backend_health_snapshot()["dead"]["paused_for"]
        with search_ddg._health_lock:
            search_ddg._health["dead"].paused_until = 0.0  # the pause is over
        self._run(fake, ["q4"])  # trial request fails
        self.assertEqual(fake.count("dead"), 4)
        second = search_ddg.backend_health_snapshot()["dead"]["paused_for"]
        self.assertGreater(second, first * 1.5, "back-off should roughly double")

    def test_an_engine_that_recovers_after_the_pause_is_used_again(self) -> None:
        behaviour = self._healthy_behaviour()
        fake = FakeSearch(behaviour)
        self._run(fake, ["q1", "q2", "q3"])
        with search_ddg._health_lock:
            search_ddg._health["dead"].paused_until = 0.0
        behaviour["dead"] = ("hits", ["https://c.example/1"])
        hits, _ = self._run(fake, ["q4"])
        self.assertIn("https://c.example/1", {h.url for h in hits})
        snapshot = search_ddg.backend_health_snapshot()["dead"]
        self.assertEqual((snapshot["pauses"], snapshot["paused_for"]), (0, 0))

    def test_when_every_engine_is_paused_the_soonest_one_is_still_tried(self) -> None:
        fake = FakeSearch({n: ("error", "down") for n in config.SEARCH_BACKENDS})
        self._run(fake, ["q1", "q2", "q3"])
        calls_before = len(fake.calls)
        self._run(fake, ["q4"])
        self.assertEqual(len(fake.calls) - calls_before, 1)

    # --- which engines are asked -------------------------------------------------------

    def test_engines_the_library_has_disabled_are_never_sent(self) -> None:
        # ddgs turns an unknown/disabled name into "auto" = ask everything, which is how a
        # "bing" request turned into a 22 s request for all engines.
        config.SEARCH_BACKENDS = ["dead", "bing", "good"]
        with mock.patch.dict("ddgs.engines.ENGINES", {"text": {"dead": object, "good": object}}, clear=True):
            fake = FakeSearch({"dead": ("error", "x"), "good": ("hits", ["https://g.example/"])})
            self._run(fake, ["q"])
        self.assertEqual(sorted(fake.backends_sent), ["dead", "good"])

    def test_the_configured_list_is_used_when_the_library_cannot_tell(self) -> None:
        config.SEARCH_BACKENDS = ["good"]
        fake = FakeSearch({"good": ("hits", ["https://g.example/"])})
        with mock.patch.dict("sys.modules", {"ddgs.engines": None}):
            hits, _ = self._run(fake, ["q"])
        self.assertEqual(len(hits), 1)

    def test_one_request_per_engine_is_sent_with_the_requested_result_count(self) -> None:
        config.RESULTS_PER_QUERY = 33
        asked: list[int] = []

        def factory(timeout):
            class C:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, *exc):
                    return False

                def text(self_inner, query, *, max_results, backend, region):
                    asked.append(max_results)
                    return [_item(f"https://{backend}.example/")]

            return C()

        params = SearchParams(field="x", region="Germany", selected_months=())
        with mock.patch.object(search_ddg, "_get_ddgs", return_value=factory):
            search_ddg.search_queries(["q"], params)
        self.assertEqual(asked, [33] * len(config.SEARCH_BACKENDS))


if __name__ == "__main__":
    unittest.main(verbosity=2)
