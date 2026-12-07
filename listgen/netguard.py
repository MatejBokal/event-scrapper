"""Pause the crawl while the internet connection is down.

Without this an outage of a few minutes runs through thousands of queued sites, each
failing at once.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import requests

from backend.config import USER_AGENT

# Any HTTP answer from any of these means we are online. The first is already used by discovery.
CHECK_URLS = (
    "https://duckduckgo.com/",
    "https://www.microsoft.com/",
    "https://www.cloudflare.com/",
)


def network_is_up(timeout: float = 5.0) -> bool:
    # requests (not a bare socket) so the check takes the same route, proxy included, as the crawl.
    for url in CHECK_URLS:
        try:
            requests.head(url, timeout=timeout, allow_redirects=False, headers={"User-Agent": USER_AGENT})
            return True
        except requests.RequestException:
            continue
    return False


def _log(line: str) -> None:
    print(line, flush=True)


class NetworkGuard:
    """Shared by all crawl workers. ``close()`` releases anyone still waiting."""

    def __init__(
        self,
        *,
        check: Callable[[], bool] | None = None,
        log: Callable[[str], None] = _log,
        interval: float = 5.0,
        remind_seconds: float = 300.0,
    ) -> None:
        self._check = check
        self._log = log
        self._interval = interval
        self._remind_seconds = remind_seconds
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._down_since: float | None = None
        self._last_message = 0.0

    def is_up(self) -> bool:
        # Looked up at call time so tests can replace network_is_up.
        return (self._check or network_is_up)()

    def wait_until_up(self) -> bool:
        """Block while offline. True once online, False if the run is being stopped."""
        while not self._closed.is_set():
            if self.is_up():
                self._report_up()
                return True
            self._report_down()
            self._closed.wait(self._interval)
        return False

    def close(self) -> None:
        self._closed.set()

    def _report_down(self) -> None:
        with self._lock:
            now = time.monotonic()
            if self._down_since is None:
                self._down_since = self._last_message = now
                self._log(
                    "Network appears to be down: crawl paused until it is back "
                    "(Ctrl-C stops; unfinished sites stay pending)."
                )
            elif now - self._last_message >= self._remind_seconds:
                self._last_message = now
                self._log(f"Still waiting for the network ({(now - self._down_since) / 60:.0f} min).")

    def _report_up(self) -> None:
        with self._lock:
            if self._down_since is None:
                return
            self._log(f"Network is back after {time.monotonic() - self._down_since:.0f} s; resuming.")
            self._down_since = None
