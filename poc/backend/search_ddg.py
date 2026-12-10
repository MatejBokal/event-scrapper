"""Web search through the free `ddgs` meta-search library — no API key.

Each query is sent to every search engine that is currently working, all at once (one request
per engine, each with a short timeout), and the answers are merged. An engine that keeps failing
is paused for a while instead of being waited for on every query.

Why not let ddgs aggregate the engines itself (``backend="a,b,c"``)? It waits for the slowest
engine, so one engine that hangs on connect makes *every* query cost its full timeout. From the
user's network DuckDuckGo hangs for ~21 s, which made one discovery task (64 queries) take ~24 min.
ddgs also tells us nothing about which engine failed, so it cannot be paused. Calling the engines
one by one lets us time each one and stop asking the dead ones.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from backend import config as _config
from backend.models import SearchHit, SearchParams
from backend.regions import get_region_profile


def _get_ddgs():
    try:
        from ddgs import DDGS

        return DDGS
    except ImportError:
        from duckduckgo_search import DDGS

        return DDGS


def _parse_results(results: list[dict], query: str) -> list[SearchHit]:
    hits: list[SearchHit] = []
    if not results:
        return hits

    for rank, item in enumerate(results, start=1):
        url = item.get("href") or item.get("url") or ""
        title = item.get("title") or ""
        snippet = item.get("body") or item.get("snippet") or ""
        if not url:
            continue
        hits.append(
            SearchHit(
                title=title.strip(),
                url=url.strip(),
                snippet=snippet.strip(),
                source_query=query,
                rank=rank,
            )
        )
    return hits


def _run_search(ddgs, query: str, search_region: str, backend: str) -> list[SearchHit]:
    results = ddgs.text(
        query,
        max_results=_config.RESULTS_PER_QUERY,
        backend=backend,
        region=search_region,
    )
    return _parse_results(results, query)


# --- which engines exist ------------------------------------------------------------------


def _available_backends() -> list[str]:
    """The configured engines that the installed ddgs really has enabled.

    ddgs treats an unknown or disabled engine name as "auto" (= ask all of them), which silently
    turns a one-engine request into a slow everything request, so such names must never be sent.
    """
    configured = list(_config.SEARCH_BACKENDS)
    try:
        from ddgs.engines import ENGINES

        enabled = set(ENGINES["text"])
    except Exception:  # noqa: BLE001 - older package / different layout: trust the config
        return configured
    usable = [name for name in configured if name in enabled]
    return usable or configured


# --- engine health ------------------------------------------------------------------------

_OK, _EMPTY, _ERROR = "ok", "empty", "error"


@dataclasses.dataclass
class _Health:
    errors: int = 0        # consecutive timeouts / connection failures
    empties: int = 0       # consecutive "no results" answers
    pauses: int = 0        # pauses in a row without a good answer in between (for the back-off)
    paused_until: float = 0.0


_health: dict[str, _Health] = {}
_health_lock = threading.Lock()


def reset_backend_health() -> None:
    """Forget which engines were paused (start of a fresh process, and tests)."""
    with _health_lock:
        _health.clear()


def backend_health_snapshot() -> dict[str, dict[str, float | int]]:
    """Per-engine counters, for logs and tests."""
    now = time.monotonic()
    with _health_lock:
        return {
            name: {
                "errors": h.errors,
                "empties": h.empties,
                "pauses": h.pauses,
                "paused_for": max(0.0, round(h.paused_until - now, 1)),
            }
            for name, h in _health.items()
        }


def _record(backend: str, outcome: str) -> None:
    with _health_lock:
        h = _health.setdefault(backend, _Health())
        if outcome == _OK:
            h.errors = h.empties = h.pauses = 0
            h.paused_until = 0.0
            return
        if outcome == _EMPTY:
            h.empties += 1
            h.errors = 0
        else:
            h.errors += 1
            h.empties = 0
        # After a pause the engine gets one trial: a single failure pauses it again.
        error_limit = 1 if h.pauses else _config.SEARCH_BACKEND_ERROR_THRESHOLD
        empty_limit = 1 if h.pauses else _config.SEARCH_BACKEND_EMPTY_THRESHOLD
        if h.errors >= error_limit or h.empties >= empty_limit:
            h.pauses += 1
            cooldown = min(
                _config.SEARCH_BACKEND_COOLDOWN_SECONDS * 2 ** (h.pauses - 1),
                _config.SEARCH_BACKEND_COOLDOWN_MAX_SECONDS,
            )
            h.paused_until = time.monotonic() + cooldown
            h.errors = h.empties = 0


def _backends_to_ask() -> list[str]:
    """Engines not currently paused. If every engine is paused, the one whose pause ends first
    is tried anyway, so a long outage still recovers and a query is never skipped silently."""
    names = _available_backends()
    now = time.monotonic()
    with _health_lock:
        ready = [n for n in names if _health.get(n, _Health()).paused_until <= now]
        if ready:
            return ready
        return [min(names, key=lambda n: _health[n].paused_until)]


# --- one query ----------------------------------------------------------------------------


def _ask_engine(DDGS, backend: str, query: str, search_region: str) -> list[SearchHit]:
    timeout = _config.SEARCH_TIMEOUT_SECONDS
    started = time.monotonic()

    def took_the_whole_timeout() -> bool:
        return time.monotonic() - started >= 0.9 * timeout

    # A fresh client per request: an engine that hangs can be abandoned without a later call
    # sharing its connection, and the cost (one TLS handshake) is small next to the request.
    try:
        with DDGS(timeout=timeout) as ddgs:
            hits = _run_search(ddgs, query, search_region, backend)
    except Exception as exc:
        # ddgs reports a request that timed out as "No results found" when the other engines
        # of its batch finished, so an "empty" answer that took the full timeout is a timeout.
        if took_the_whole_timeout() and _is_empty_answer(exc):
            raise TimeoutError(f"no answer within {timeout:g}s") from exc
        raise
    if not hits and took_the_whole_timeout():
        raise TimeoutError(f"no answer within {timeout:g}s")
    return hits


def _is_empty_answer(exc: Exception) -> bool:
    return "no results" in str(exc).lower()


def _merge(per_backend: dict[str, list[SearchHit]]) -> list[SearchHit]:
    """Interleave the engines' lists (every engine's #1 first, then every #2, ...), drop repeated
    URLs, and number the result so ``rank`` means position in the merged list."""
    lists = [hits for hits in per_backend.values() if hits]
    merged: list[SearchHit] = []
    seen: set[str] = set()
    for position in range(max((len(hits) for hits in lists), default=0)):
        for hits in lists:
            if position >= len(hits):
                continue
            hit = hits[position]
            key = hit.url.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            merged.append(dataclasses.replace(hit, rank=len(merged) + 1))
    return merged


# Added to SEARCH_TIMEOUT_SECONDS for the overall wait on one query (thread start-up, a slow TLS
# handshake): the library's own timeout normally ends each request first.
_DEADLINE_SLACK_SECONDS = 3.0


def _search_one_query(DDGS, query: str, search_region: str) -> list[SearchHit]:
    backends = _backends_to_ask()
    executor = ThreadPoolExecutor(max_workers=len(backends), thread_name_prefix="search")
    futures = {
        executor.submit(_ask_engine, DDGS, backend, query, search_region): backend
        for backend in backends
    }
    deadline = _config.SEARCH_TIMEOUT_SECONDS + _DEADLINE_SLACK_SECONDS
    done, not_done = wait(futures, timeout=deadline)
    # A request that ignored its timeout is abandoned, not waited for.
    executor.shutdown(wait=False, cancel_futures=True)

    per_backend: dict[str, list[SearchHit]] = {}
    problems: list[str] = []
    for future in done:
        backend = futures[future]
        try:
            hits = future.result()
        except Exception as exc:  # noqa: BLE001 - any engine failure is just "this engine failed"
            if _is_empty_answer(exc):
                _record(backend, _EMPTY)
            else:
                _record(backend, _ERROR)
                problems.append(f"{backend}: {type(exc).__name__}: {str(exc)[:80]}")
            continue
        if hits:
            _record(backend, _OK)
            per_backend[backend] = hits
        else:
            _record(backend, _EMPTY)
    for future in not_done:
        backend = futures[future]
        _record(backend, _ERROR)
        problems.append(f"{backend}: no answer within {deadline:g}s")

    merged = _merge(per_backend)
    if merged:
        return merged
    raise RuntimeError("; ".join(problems) if problems else "No results found.")


def search_queries(
    queries: list[str],
    params: SearchParams | None = None,
) -> tuple[list[SearchHit], list[str]]:
    DDGS = _get_ddgs()
    hits: list[SearchHit] = []
    errors: list[str] = []

    profile = get_region_profile(
        params.region if params else "Worldwide",
        params.custom_region if params else "",
    )
    search_region = profile.search_region

    for query_index, query in enumerate(queries):
        if query_index > 0:
            time.sleep(_config.REQUEST_DELAY_SECONDS)

        try:
            hits.extend(_search_one_query(DDGS, query, search_region))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Query '{query}' failed: {exc}")

    return hits, errors
