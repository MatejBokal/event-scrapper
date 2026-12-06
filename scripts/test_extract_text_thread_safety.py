"""trafilatura must never run in two threads at once (it shares one lxml parser).

Concurrent use crashed the whole Python process with a native access violation inside
lxml.etree. The crawl runs several sites in parallel threads, so crawler._extract_text
serialises the trafilatura call.

    python scripts/test_extract_text_thread_safety.py
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "poc"))

from backend import crawler  # noqa: E402


class ExtractTextThreadSafetyTests(unittest.TestCase):
    def test_trafilatura_never_runs_in_two_threads_at_once(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
