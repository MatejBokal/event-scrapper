"""Entry point: python -m listgen (from repo root)."""

from __future__ import annotations

import logging
import os
import sys
import traceback
from pathlib import Path
from typing import Callable

_repo_root = Path(__file__).resolve().parents[1]
for _path in (_repo_root, _repo_root / "poc"):
    _path_str = str(_path)
    if _path_str not in sys.path:
        sys.path.insert(0, _path_str)

from listgen.runner import main


def run(entry: Callable[[], int]) -> int:
    """Run ``entry`` and return the exit code; an error is printed here, never raised."""
    try:
        return int(entry() or 0)
    except KeyboardInterrupt:
        traceback.print_exc()
        return 130
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    except BaseException:
        traceback.print_exc()
        return 1


def leave(code: int) -> None:
    """Flush and end the process now.

    A site that times out leaves its fetch running on a thread, and a page that needed a browser
    leaves that browser's driver running. None of them are daemon threads, so a normal exit waits
    for them: the Q2 run printed "Done." and then sat there for as long as one stuck fetch
    lasted. Everything is saved before this point, so there is nothing left to wait for.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    logging.shutdown()
    os._exit(code)


if __name__ == "__main__":
    leave(run(main))
