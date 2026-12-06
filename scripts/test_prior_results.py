"""Prior-run domains and leads are skipped by the next listgen run."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

from listgen.domain_memory import DomainMemory  # noqa: E402
from listgen.export import write_workbook  # noqa: E402
from listgen.links_export import DedupedCrawlTarget, TaskContext, build_crawl_queue  # noqa: E402
from listgen.prior_results import load_prior_exports, prior_workbook_paths  # noqa: E402
from listgen.results_dedup import ResultDedupIndex  # noqa: E402


class PriorResultTests(unittest.TestCase):
    def test_workbook_paths_skip_current_run_and_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "results_2026-01-01_00-00-00.xlsx").write_bytes(b"")
            (root / "results_2026-02-02_00-00-00.xlsx").write_bytes(b"")
            (root / "results_2026-02-02_00-00-00_deduped.xlsx").write_bytes(b"")
            (root / "results_2026-03-03_00-00-00.xlsx.bak-1").write_bytes(b"")
            paths = prior_workbook_paths(
                root,
                exclude_names={"results_2026-02-02_00-00-00.xlsx"},
            )
            self.assertEqual([path.name for path in paths], ["results_2026-01-01_00-00-00.xlsx"])

    def test_prior_domain_is_not_crawled_and_email_is_not_exported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workbook = root / "results_2026-07-13_00-00-05.xlsx"
            write_workbook(
                workbook,
                [
                    {
                        "country": "Germany",
                        "city": "Berlin",
                        "field": "Healthcare",
                        "months": "2026-09",
                        "conference_name": "Old Summit",
                        "conference_url": "https://www.old-summit.de/2026",
                        "search_title": "Old Summit",
                        "url_score": 10,
                        "has_email": True,
                        "source": "search",
                        "event_date": "2026-09-01",
                        "venue_city": "Berlin",
                    }
                ],
                [
                    {
                        "country": "Germany",
                        "city": "Berlin",
                        "field": "Healthcare",
                        "months": "2026-09",
                        "conference_name": "Old Summit",
                        "conference_url": "https://www.old-summit.de/2026",
                        "event_date": "2026-09-01",
                        "location": "Berlin",
                        "organizer_name": "Ada",
                        "organizer_email": "Ada@Old-Summit.de",
                        "organizer_role": "",
                        "contact_quality": "named_organizer",
                        "source_url": "https://www.old-summit.de/contact",
                        "evidence_snippet": "",
                        "confidence": 80,
                        "language": "de",
                    }
                ],
            )
            current = root / "results_2026-11-08_13-14-59.xlsx"
            prior = load_prior_exports(
                root,
                exclude_names={current.name},
                countries=["Germany"],
            )
            self.assertEqual(prior.files, [workbook.name])
            self.assertEqual(prior.lead_email_count, 1)

            memory = DomainMemory(root / "denylist.json")
            memory.remember_prior_url("https://www.eventbrite.com/e/old")
            added = memory.remember_prior_rows(prior.conferences, prior.leads)
            self.assertEqual(added, 1)
            self.assertEqual(memory.should_skip("https://old-summit.de/2027"), "prior_run")
            self.assertIsNone(memory.should_skip("https://new-event.de/2027"))
            self.assertIsNone(memory.should_skip("https://www.eventbrite.com/e/other"))

            index = ResultDedupIndex()
            index.ingest(prior.conferences, prior.leads, prior=True)
            self.assertEqual(index.conference_count, 0)
            self.assertEqual(index.lead_count, 0)
            kept_leads = index.filter_new_leads(
                [
                    {
                        "organizer_email": "ada@old-summit.de",
                        "organizer_name": "Ada",
                        "source_url": "https://old-summit.de/2027",
                    },
                    {
                        "organizer_email": "new@example.de",
                        "organizer_name": "Bea",
                        "source_url": "https://new-event.de/contact",
                    },
                ]
            )
            self.assertEqual([row["organizer_email"] for row in kept_leads], ["new@example.de"])
            self.assertEqual(index.lead_count, 1)
            kept_conf = index.filter_new_conferences(
                [{"conference_url": "https://old-summit.de/2027", "country": "Germany"}]
            )
            self.assertEqual(kept_conf, [])

            ctx = TaskContext(
                country="Germany",
                city="Berlin",
                field="Healthcare",
                months_label="2027-01",
                selected_months=("2027-01",),
                task_key="Germany|Berlin|Healthcare|2027-01",
                region_name="Germany",
            )
            queue = build_crawl_queue(
                [
                    {
                        "link_type": "crawl_target",
                        "crawl_status": "pending",
                        "url": "https://old-summit.de/2027",
                        "title": "old",
                        "snippet": "",
                        "url_score": "50",
                        "found_in_tasks": ctx.task_key,
                        "parent_url": "",
                    },
                    {
                        "link_type": "crawl_target",
                        "crawl_status": "pending",
                        "url": "https://new-event.de/2027",
                        "title": "new",
                        "snippet": "",
                        "url_score": "40",
                        "found_in_tasks": ctx.task_key,
                        "parent_url": "",
                    },
                ],
                {ctx.task_key: ctx},
                domain_memory=memory,
            )
            self.assertEqual([item.site.url for item in queue], ["https://new-event.de/2027"])
            self.assertIsInstance(queue[0], DedupedCrawlTarget)

    def test_only_the_run_country_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            germany = root / "results_2026-07-13_00-00-05.xlsx"
            croatia = root / "results_2026-07-31_11-49-48.xlsx"
            write_workbook(
                germany,
                [
                    {
                        "country": "Germany",
                        "conference_url": "https://berlin-summit.de/",
                        "conference_name": "Berlin",
                    }
                ],
                [
                    {
                        "country": "Germany",
                        "conference_url": "https://berlin-summit.de/",
                        "organizer_email": "ada@berlin-summit.de",
                        "source_url": "https://berlin-summit.de/contact",
                    }
                ],
            )
            write_workbook(
                croatia,
                [
                    {
                        "country": "Croatia",
                        "conference_url": "https://zagreb-summit.hr/",
                        "conference_name": "Zagreb",
                    }
                ],
                [
                    {
                        "country": "Croatia",
                        "conference_url": "https://zagreb-summit.hr/",
                        "organizer_email": "iva@zagreb-summit.hr",
                        "source_url": "https://zagreb-summit.hr/contact",
                    }
                ],
            )
            prior = load_prior_exports(root, countries=["Germany"])
            self.assertEqual(prior.files, [germany.name])
            self.assertEqual(
                [row["conference_url"] for row in prior.conferences],
                ["https://berlin-summit.de/"],
            )
            self.assertEqual(prior.lead_email_count, 1)
            self.assertEqual(prior.leads[0]["organizer_email"], "ada@berlin-summit.de")


if __name__ == "__main__":
    unittest.main()
