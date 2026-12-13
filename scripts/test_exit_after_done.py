"""A finished listgen run must end the process, even with a stuck fetch thread left behind.

The Q2 run on 2026-12-13 printed "Done." and then never returned to the prompt: sites that timed out
leave their fetch on a non-daemon thread, and Python waits for those at exit. ``listgen.__main__.leave``
ends the process at once. No network; each case starts a short-lived python process.

Run: python scripts/test_exit_after_done.py
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LEFTOVER = "import threading, time; threading.Thread(target=time.sleep, args=(120,)).start()\n"


def _run(body: str, *, timeout: float) -> subprocess.CompletedProcess[str]:
    code = LEFTOVER + "from listgen.__main__ import run, leave\n" + body
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class ExitAfterDone(unittest.TestCase):
    def test_without_leave_a_leftover_thread_keeps_the_process_alive(self) -> None:
        # The behaviour that hid the end of the Q2 run.
        with self.assertRaises(subprocess.TimeoutExpired):
            subprocess.run(
                [sys.executable, "-c", LEFTOVER],
                cwd=REPO,
                capture_output=True,
                timeout=4,
            )

    def test_a_finished_run_ends_at_once_despite_the_leftover_thread(self) -> None:
        done = _run("print('Done.', flush=True)\nleave(run(lambda: 0))\n", timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Done.", done.stdout)

    def test_the_output_is_flushed_before_the_process_ends(self) -> None:
        done = _run("import sys\nsys.stdout.write('last line without newline')\nleave(run(lambda: 0))\n", timeout=30)
        self.assertEqual(done.stdout, "last line without newline")

    def test_an_error_is_printed_and_gives_exit_code_1(self) -> None:
        body = "def boom():\n    raise ValueError('bad settings')\nleave(run(boom))\n"
        done = _run(body, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn("ValueError: bad settings", done.stderr)

    def test_ctrl_c_prints_the_traceback_and_gives_exit_code_130(self) -> None:
        body = "def stop():\n    raise KeyboardInterrupt\nleave(run(stop))\n"
        done = _run(body, timeout=30)
        self.assertEqual(done.returncode, 130)
        self.assertIn("KeyboardInterrupt", done.stderr)

    def test_system_exit_keeps_its_code_and_message(self) -> None:
        done = _run("import sys\nleave(run(lambda: sys.exit(2)))\n", timeout=30)
        self.assertEqual(done.returncode, 2)
        message = _run("import sys\nleave(run(lambda: sys.exit('no such file')))\n", timeout=30)
        self.assertEqual(message.returncode, 1)
        self.assertIn("no such file", message.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
