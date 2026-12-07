"""Put sites that were never really fetched back into the latest run's crawl queue.

A network drop used to leave sites marked done with nothing fetched. This takes them off the
run's done list so that the next resume crawls them again.

    python -m listgen.requeue            # show what would change, change nothing
    python -m listgen.requeue --apply    # back up, then change the done list
    python -m listgen                    # resume as usual

A different settings file can be given as an argument, as with ``python -m listgen``.
Do not run this while a crawl is running.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

_repo_root = Path(__file__).resolve().parents[1]
for _path in (_repo_root, _repo_root / "poc"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from backend.domains import is_gateway_domain  # noqa: E402

from listgen import runner  # noqa: E402
from listgen.crawl_journal import (  # noqa: E402
    JournalPaths,
    journal_paths_for_checkpoint,
    journal_paths_from_payload,
)
from listgen.domain_memory import registrable_host  # noqa: E402
from listgen.export import read_workbook  # noqa: E402
from listgen.links_export import normalize_link_url  # noqa: E402
from listgen.results_journal import iter_jsonl  # noqa: E402
from listgen.run_files import load_crawl_progress, progress_sidecar_path  # noqa: E402
from listgen.settings_loader import LISTGEN_ROOT, apply_settings, load_settings  # noqa: E402
from listgen.skip_log import resolve_skip_log_path  # noqa: E402

NOT_FETCHED = "nothing could be fetched"
GATEWAY = "ticket/listing page with no outcome logged under its URL"


class RequeueError(Exception):
    """The run is not in a state this tool can safely change."""


@dataclass
class RequeuePlan:
    run_stamp: str
    journal: JournalPaths
    done: set[str]
    done_source: str
    requeue: dict[str, str]  # url_key -> why
    pending_before: int
    backup_files: list[Path]
    output_path: Path
    progress_path: Path


def _read_done(checkpoint: Path, journal: JournalPaths, progress: dict[str, Any]) -> tuple[set[str], str]:
    """The run's done list, without writing anything.

    Checkpoint parts are globbed rather than walked in sequence: when middle parts have been
    deleted, the runner's own loader stops at the gap and does not see the newest one.
    """
    if journal.done_log.exists() and journal.done_log.stat().st_size > 0:
        lines = journal.done_log.read_text(encoding="utf-8").splitlines()
        return {key for key in (normalize_link_url(line) for line in lines) if key}, journal.done_log.name

    urls: set[str] = set(progress.get("crawl_completed_urls") or [])
    parts = [checkpoint, *checkpoint.parent.glob(f"{checkpoint.stem}_part*{checkpoint.suffix}")]
    used: list[str] = []
    for part in parts:
        if not part.exists():
            continue
        try:
            found = json.loads(part.read_text(encoding="utf-8")).get("crawl_completed_urls") or []
        except (OSError, ValueError) as exc:
            raise RequeueError(f"Cannot read checkpoint file {part.name}: {exc}") from exc
        if found:
            urls.update(found)
            used.append(part.name)
    return {key for key in (normalize_link_url(url) for url in urls) if key}, ", ".join(sorted(used))


def plan_requeue(settings: dict[str, Any]) -> RequeuePlan:
    latest = runner._load_latest_run(runner._latest_run_path(settings, test_run=False))
    if not latest:
        raise RequeueError("No latest_run.json: there is no run to re-queue.")
    output_path, checkpoint, _links, _deduped = runner._paths_from_latest_run(latest)
    run_stamp = str(latest.get("run_stamp") or "")

    progress = load_crawl_progress(checkpoint)
    if not progress or not checkpoint.exists():
        raise RequeueError(f"Checkpoint or its progress file is missing for run {run_stamp}.")
    journal = journal_paths_from_payload(progress) or journal_paths_for_checkpoint(checkpoint)
    if not journal.queue.exists():
        raise RequeueError(f"{journal.queue.name} is missing: this run cannot be resumed from a queue.")

    wanted = {
        runner._task_key(country, city, field, months_label)
        for country, city, field, _months, months_label in runner._build_tasks(
            settings, test_run=False, test_city=""
        )
    }
    missing = wanted - set(progress.get("discovery_completed") or [])
    if missing:
        raise RequeueError(
            f"{len(missing)} of {len(wanted)} search tasks in the settings are not finished in run "
            f"{run_stamp}. Use the settings the run was made with."
        )

    done, done_source = _read_done(checkpoint, journal, progress)
    expected = int(progress.get("crawl_done_count") or 0)
    if not done or len(done) < expected * 0.98:
        raise RequeueError(
            f"Found only {len(done)} of the {expected} sites this run marked done. "
            "A checkpoint file is probably missing, so nothing was changed."
        )

    skip_path = resolve_skip_log_path(settings, LISTGEN_ROOT.parent, run_stamp=run_stamp)
    if not skip_path.exists():
        raise RequeueError(f"Skip log {skip_path.name} is missing: cannot tell which sites failed.")
    last_reason: dict[str, str] = {}
    for row in iter_jsonl(skip_path):
        key = normalize_link_url(str(row.get("url") or ""))
        if key:
            last_reason[key] = str(row.get("reason") or "")  # later lines win

    conferences = list(read_workbook(output_path)[0]) + iter_jsonl(journal.conferences_jsonl)
    exported_hosts = {registrable_host(str(row.get("conference_url") or "")) for row in conferences}

    requeue: dict[str, str] = {}
    pending = 0
    for record in iter_jsonl(journal.queue):
        url = str(record.get("url") or "")
        key = normalize_link_url(str(record.get("url_key") or url))
        if key not in done:
            pending += 1
            continue
        if registrable_host(url) in exported_hosts:
            continue
        reason = last_reason.get(key)
        if reason == "no_pages":
            requeue[key] = NOT_FETCHED
        elif reason is None and is_gateway_domain(url):
            requeue[key] = GATEWAY

    return RequeuePlan(
        run_stamp=run_stamp,
        journal=journal,
        done=done,
        done_source=done_source,
        requeue=requeue,
        pending_before=pending,
        backup_files=[
            journal.done_log,
            journal.conferences_jsonl,
            journal.leads_jsonl,
            progress_sidecar_path(checkpoint),
            skip_path,
            output_path,
        ],
        output_path=output_path,
        progress_path=progress_sidecar_path(checkpoint),
    )


def apply_requeue(plan: RequeuePlan) -> Path:
    """Back up what a resume will change, then rewrite the done list. Returns the backup folder."""
    # A sub-folder, so the copied workbook is not picked up as an earlier run's results.
    backup = plan.output_path.parent / f"backup_requeue_{datetime.now():%Y-%m-%d_%H-%M-%S}"
    backup.mkdir(parents=True, exist_ok=False)
    for path in plan.backup_files:
        if path.exists():
            shutil.copy2(path, backup / path.name)

    remaining = sorted(plan.done - set(plan.requeue))
    temporary = plan.journal.done_log.with_name(plan.journal.done_log.name + ".tmp")
    # Never leave the log empty: the runner would then fall back to the checkpoint's list.
    temporary.write_text("".join(f"{key}\n" for key in remaining) or "#\n", encoding="utf-8")
    os.replace(temporary, plan.journal.done_log)

    # Keep the progress file's count in step, or a second run of this tool would think
    # part of the done list had gone missing.
    progress = json.loads(plan.progress_path.read_text(encoding="utf-8"))
    progress["crawl_done_count"] = len(remaining)
    plan.progress_path.write_text(json.dumps(progress, indent=2, ensure_ascii=False), encoding="utf-8")
    return backup


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    unknown = [arg for arg in args if arg != "--apply" and not arg.endswith(".json")]
    if unknown:
        print(f"Unknown argument(s): {' '.join(unknown)}\nUsage: python -m listgen.requeue [settings.json] [--apply]")
        return 2
    paths = [arg for arg in args if arg.endswith(".json")]
    settings = load_settings(Path(paths[0]) if paths else None)
    apply_settings(settings)

    try:
        plan = plan_requeue(settings)
    except RequeueError as exc:
        print(f"Nothing changed. {exc}")
        return 1

    print(f"Run {plan.run_stamp}: {len(plan.done)} sites marked done ({plan.done_source}), "
          f"{plan.pending_before} still pending.")
    if not plan.requeue:
        print("Nothing to re-queue.")
        if plan.pending_before:
            print(f"{plan.pending_before} sites are waiting to be crawled: python -m listgen")
        return 0
    print(f"Sites to crawl again: {len(plan.requeue)}")
    for why, count in Counter(plan.requeue.values()).most_common():
        print(f"  {count:5d}  {why}")
    for key in list(plan.requeue)[:5]:
        print(f"         e.g. {key}")
    print(f"The next resume would crawl {len(plan.requeue) + plan.pending_before} sites.")

    if "--apply" not in args:
        print("\nDry run: nothing was changed. Add --apply to do it.")
        return 0

    backup = apply_requeue(plan)
    print(f"\nDone list updated: {plan.journal.done_log.name}")
    print(f"Backup of the previous files: {backup}")
    if not settings.get("resume", True):
        print('Warning: "resume" is false in the settings. Set it to true before the next run.')
    print("Now run: python -m listgen")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
