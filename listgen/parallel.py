"""Run crawl targets on a thread pool while every state change stays on one thread.

The bulk crawl is network-bound: one site at a time leaves the machine idle most of the
time. ``run_pipelined`` splits each item into three steps:

* ``prepare(item)``  - main thread. Cheap decisions that depend on earlier results
  (domain memory, skip rules). Returns a job, or ``None`` to skip the item.
* ``work(job)``      - worker thread. Fetching, gates, extraction. Must not touch shared
  run state (journal, checkpoint, dedup index, domain memory).
* ``finish(job, outcome)`` - main thread. Applies the outcome to the shared state.

With ``workers <= 1`` nothing runs on a thread: items go through prepare -> work -> finish
one after another, exactly like the old serial loop.

Items that share a ``group_of`` key (the host) are never in flight together, so a site is
never fetched by two workers at once. A blocked item is held back and retried after the
earlier one has been finished, so it sees the same state a serial run would.
"""

from __future__ import annotations

import concurrent.futures as cf
import time
from collections import deque
from typing import Any, Callable, Hashable, Iterable, TypeVar

Item = TypeVar("Item")
Job = TypeVar("Job")
Outcome = TypeVar("Outcome")

MAX_WORKERS = 8
# How many same-group items may wait for their group to free up before we stop reading
# ahead. They are tiny (a queue record each); the cap only bounds a pathological queue.
_MAX_DEFERRED = 256
# A job in flight this long is named in the log (and again every further interval), so a stuck
# site is visible instead of silently holding the end of a run.
STALL_REPORT_SECONDS = 600.0


def run_pipelined(
    items: Iterable[Item],
    *,
    prepare: Callable[[Item], Job | None],
    work: Callable[[Job], Outcome],
    finish: Callable[[Job, Outcome], None],
    workers: int = 1,
    group_of: Callable[[Item], Hashable | None] | None = None,
    log: Callable[[str], None] = print,
    describe: Callable[[Job], str] | None = None,
    stall_report_seconds: float = STALL_REPORT_SECONDS,
) -> None:
    """Process ``items`` with up to ``workers`` ``work`` calls in flight.

    Exceptions from ``prepare``, ``work`` or ``finish`` (and KeyboardInterrupt) stop the run
    and propagate to the caller, like they did in the serial loop. Jobs still in flight are
    not finished, so the caller never records them as done and a resume redoes them.
    """
    if workers <= 1:
        for item in items:
            job = prepare(item)
            if job is None:
                continue
            finish(job, work(job))
        return

    source = iter(items)
    deferred: deque[Item] = deque()
    in_flight: dict[cf.Future[Any], tuple[int, Job, Hashable | None]] = {}
    busy: set[Hashable] = set()
    sequence = 0
    started: dict[cf.Future[Any], float] = {}
    reported_at_age: dict[cf.Future[Any], float] = {}

    def report_slow_jobs() -> None:
        now = time.monotonic()
        for future, (_seq, job, _key) in in_flight.items():
            if future.done():
                continue
            age = now - started[future]
            if age >= stall_report_seconds and age - reported_at_age.get(future, 0.0) >= stall_report_seconds:
                reported_at_age[future] = age
                what = describe(job) if describe is not None else "a site"
                log(
                    f"Still waiting for {what} after {age / 60:.0f} min "
                    f"({len(in_flight)} site(s) in flight). Ctrl-C is safe: unfinished sites "
                    f"are crawled again on resume."
                )

    def group(item: Item) -> Hashable | None:
        return group_of(item) if group_of is not None else None

    def next_item() -> Item | None:
        # Deferred items go first, in their original order.
        for _ in range(len(deferred)):
            item = deferred.popleft()
            key = group(item)
            if key is not None and key in busy:
                deferred.append(item)
                continue
            return item
        for item in source:
            key = group(item)
            if key is not None and key in busy:
                deferred.append(item)
                if len(deferred) >= _MAX_DEFERRED:
                    return None
                continue
            return item
        return None

    executor = cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="listgen-crawl")
    try:
        while True:
            while len(in_flight) < workers:
                item = next_item()
                if item is None:
                    break
                job = prepare(item)
                if job is None:
                    continue
                key = group(item)
                if key is not None:
                    busy.add(key)
                sequence += 1
                future = executor.submit(work, job)
                in_flight[future] = (sequence, job, key)
                started[future] = time.monotonic()

            if not in_flight:
                break

            done, _pending = cf.wait(
                in_flight, timeout=stall_report_seconds, return_when=cf.FIRST_COMPLETED
            )
            report_slow_jobs()
            # Apply in dispatch order so simultaneous completions are deterministic.
            for future in sorted(done, key=lambda f: in_flight[f][0]):
                _seq, job, key = in_flight.pop(future)
                started.pop(future, None)
                reported_at_age.pop(future, None)
                if key is not None:
                    busy.discard(key)
                finish(job, future.result())
    except BaseException:
        if in_flight:
            log(
                f"Stopping with {len(in_flight)} site(s) still in flight; they were not "
                f"saved as done and will be crawled again on resume."
            )
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
