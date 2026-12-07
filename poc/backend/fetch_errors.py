"""Tell "this page does not work" apart from "the fetch itself failed".

A 404 is an answer about the site. A DNS failure, refused connection or timeout may just as
well be our own network being down, so it must not be recorded as a verdict on the site.
"""

from __future__ import annotations

import threading

import requests

# Statuses that mean "try again later" rather than "this page is not here".
_TEMPORARY_STATUS = frozenset({408, 429, 500, 502, 503, 504})

_lock = threading.Lock()
_count = 0


def is_retryable(exc: BaseException) -> bool:
    """True when the same fetch could well succeed later."""
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        return response is not None and response.status_code in _TEMPORARY_STATUS
    return isinstance(
        exc,
        (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError),
    )


def note(exc: BaseException) -> None:
    """Count a retryable failure, including ones the caller goes on to swallow."""
    global _count
    if is_retryable(exc):
        with _lock:
            _count += 1


def retryable_error_count() -> int:
    """Running total. Compare before and after a step to see whether any fetch in it failed."""
    return _count
