"""Load finished listgen workbooks so a new run can skip known domains and leads."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


@dataclass
class PriorExports:
    files: list[str] = field(default_factory=list)
    conferences: list[dict[str, Any]] = field(default_factory=list)
    leads: list[dict[str, Any]] = field(default_factory=list)

    @property
    def lead_email_count(self) -> int:
        emails: set[str] = set()
        for row in self.leads:
            email = str(row.get("organizer_email") or "").strip().lower()
            if email:
                emails.add(email)
        return len(emails)


def prior_workbook_paths(directory: Path, *, exclude_names: set[str] | None = None) -> list[Path]:
    """Stamped results workbooks, skipping backups, deduped copies, and this run."""
    excluded = {name.lower() for name in (exclude_names or set())}
    if not directory.is_dir():
        return []
    paths: list[Path] = []
    for path in sorted(directory.glob("results_*.xlsx")):
        lowered = path.name.lower()
        if ".bak" in lowered or "_deduped" in lowered or lowered in excluded:
            continue
        paths.append(path)
    return paths


def _country_tokens(value: Any) -> set[str]:
    return {part.strip() for part in str(value or "").split(";") if part.strip()}


def _matches_country(row: dict[str, Any], countries: set[str]) -> bool:
    if not countries:
        return True
    return bool(_country_tokens(row.get("country")) & countries)


def load_prior_exports(
    directory: Path,
    *,
    exclude_names: set[str] | None = None,
    countries: Iterable[str] | None = None,
) -> PriorExports:
    """Load earlier results, keeping only rows for the countries in this run."""
    from listgen.export import read_workbook

    wanted = {str(country).strip() for country in (countries or []) if str(country).strip()}
    exports = PriorExports()
    for path in prior_workbook_paths(directory, exclude_names=exclude_names):
        conferences, leads = read_workbook(path)
        conferences = [row for row in conferences if _matches_country(row, wanted)]
        leads = [row for row in leads if _matches_country(row, wanted)]
        if not conferences and not leads:
            continue
        exports.files.append(path.name)
        exports.conferences.extend(conferences)
        exports.leads.extend(leads)
    return exports
