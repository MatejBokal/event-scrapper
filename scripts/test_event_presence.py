"""Unit tests for event date + city hard gate.

``event_presence`` only accepts dates from 60 days ago to 3 years ahead of *today*, so every
event date in these tests is built relative to today. Hard-coded calendar dates fall out of
that window as time passes and make the tests fail for reasons unrelated to the code.
"""

from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

from backend.event_presence import (  # noqa: E402
    assess_event_presence,
    choose_event_date,
    extract_dates_from_text,
    extract_from_json_ld,
    extract_times_from_text,
    match_city_allowlist,
)
from backend.models import CrawledPage  # noqa: E402
from listgen.country_data import get_cities, get_city_allowlist  # noqa: E402

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def in_days(days: int) -> date:
    """A date ``days`` from today (inside the module's accepted window for 0 <= days <= ~1000)."""
    return date.today() + timedelta(days=days)


def written(value: date) -> str:
    """'15 September 2026' style, as it appears on conference sites."""
    return f"{value.day} {MONTH_NAMES[value.month - 1]} {value.year}"


def month_label(value: date) -> str:
    return f"{value.year}-{value.month:02d}"


class EventPresenceTests(unittest.TestCase):
    def test_extract_iso_and_textual_dates(self) -> None:
        textual, iso = in_days(30), in_days(60)
        text = f"Join us on {written(textual)} in Zurich. Also {iso.isoformat()}."
        dates = extract_dates_from_text(text)
        self.assertIn(textual, dates)
        self.assertIn(iso, dates)

    def test_year_only_is_not_enough(self) -> None:
        self.assertEqual(extract_dates_from_text(f"Conference {date.today().year} in Basel"), [])

    def test_json_ld_event(self) -> None:
        start = in_days(90)
        html = f"""
        <html><head>
        <script type="application/ld+json">
        {{
          "@type": "Event",
          "name": "Swiss AI Summit",
          "startDate": "{start.isoformat()}T09:00:00+01:00",
          "location": {{"@type": "Place", "address": {{"addressLocality": "Bern"}}}}
        }}
        </script>
        </head><body></body></html>
        """
        dates, locations, has_time = extract_from_json_ld(html)
        self.assertEqual(dates, [start])
        self.assertTrue(any("Bern" in loc for loc in locations))
        self.assertTrue(has_time)

    def test_time_detection(self) -> None:
        self.assertTrue(extract_times_from_text("Doors open 09:00"))
        self.assertTrue(extract_times_from_text("Starts at 9:30 a.m."))
        self.assertFalse(extract_times_from_text("Version 2026.10 release notes"))

    def test_city_allowlist_aliases(self) -> None:
        cities = ["Zurich", "Zürich", "Geneva", "Basel"]
        self.assertEqual(match_city_allowlist("Welcome to Zürich 2026", cities), "Zürich")
        self.assertIsNone(match_city_allowlist("Private chauffeur service", cities))

    def test_hard_gate_requires_both(self) -> None:
        allow = ["Zurich", "Basel", "Bern"]
        event_day = in_days(45)
        pages = [
            CrawledPage(
                url="https://example.com/conf",
                title="AI Summit",
                page_type="home",
                extracted_text=f"The AI Summit takes place on {written(event_day)} in Zurich.",
                conference_url="https://example.com/conf",
                html="",
            )
        ]
        ok = assess_event_presence(pages, allow)
        self.assertTrue(ok.passes)
        self.assertEqual(ok.event_date, event_day)
        self.assertEqual(ok.matched_city, "Zurich")
        self.assertFalse(ok.has_time)

        no_date = [
            CrawledPage(
                url="https://example.com/about",
                title="About us Zurich",
                page_type="about",
                extracted_text="We are based in Zurich and love events.",
                conference_url="https://example.com/about",
            )
        ]
        bad = assess_event_presence(no_date, allow)
        self.assertFalse(bad.passes)
        self.assertEqual(bad.reason, "missing_date")

        no_city = [
            CrawledPage(
                url="https://example.com/berlin",
                title="Security Essen",
                page_type="home",
                extracted_text=f"Security fair on {written(in_days(75))} in Essen.",
                conference_url="https://example.com/berlin",
            )
        ]
        bad2 = assess_event_presence(no_city, allow)
        self.assertFalse(bad2.passes)
        self.assertEqual(bad2.reason, "missing_city")

    def test_date_and_time_can_be_on_different_pages(self) -> None:
        allow = ["Zurich", "Basel"]
        event_day = in_days(20)
        pages = [
            CrawledPage(
                url="https://example.com/",
                title="Home",
                page_type="home",
                extracted_text="Welcome to our conference in Zurich.",
                conference_url="https://example.com/",
            ),
            CrawledPage(
                url="https://example.com/agenda",
                title="Agenda",
                page_type="agenda",
                extracted_text=f"Day 1 — {written(event_day)}. Opening at 09:30.",
                conference_url="https://example.com/",
            ),
            CrawledPage(
                url="https://example.com/contact",
                title="Contact",
                page_type="contact",
                extracted_text="Organizer: events@example.com",
                conference_url="https://example.com/",
            ),
        ]
        presence = assess_event_presence(pages, allow)
        self.assertTrue(presence.passes)
        self.assertEqual(presence.event_date, event_day)
        self.assertEqual(presence.matched_city, "Zurich")
        self.assertTrue(presence.has_time)

    def test_selected_months_prefer_target_over_earlier_date(self) -> None:
        allow = ["Munich", "Berlin"]
        earlier, target = in_days(10), in_days(400)
        pages = [
            CrawledPage(
                url="https://example.com/conf",
                title="BIO-Europe",
                page_type="home",
                extracted_text=(
                    f"Updated {written(earlier)}. BIO-Europe takes place on {written(target)} in Munich."
                ),
                conference_url="https://example.com/conf",
                html="",
            )
        ]
        presence = assess_event_presence(pages, allow, selected_months=(month_label(target),))
        self.assertTrue(presence.passes)
        self.assertEqual(presence.event_date, target)

    def test_date_outside_target_year_is_rejected(self) -> None:
        allow = ["Berlin"]
        event_day = in_days(30)
        pages = [
            CrawledPage(
                url="https://example.com/old",
                title="Old summit",
                page_type="home",
                extracted_text=f"The summit was on {written(event_day)} in Berlin.",
                conference_url="https://example.com/old",
                html="",
            )
        ]
        presence = assess_event_presence(
            pages, allow, selected_months=(f"{event_day.year + 1}-01",)
        )
        self.assertFalse(presence.passes)
        self.assertEqual(presence.reason, "outside_target_months")

    def test_same_year_date_is_kept_when_month_misses(self) -> None:
        chosen, reason = choose_event_date(
            [date(2027, 3, 4), date(2026, 6, 8)],
            ("2027-01",),
        )
        self.assertEqual(chosen, date(2027, 3, 4))
        self.assertEqual(reason, "")

    def test_json_ld_date_beats_earlier_text_date_in_range(self) -> None:
        text_day, ld_day = in_days(100), in_days(200)
        html = f"""
        <html><head>
        <script type="application/ld+json">
        {{"@type": "Event", "startDate": "{ld_day.isoformat()}", "location": "Berlin"}}
        </script>
        </head><body>Newsletter {written(text_day)} in Berlin.</body></html>
        """
        pages = [
            CrawledPage(
                url="https://example.com/event",
                title="Summit",
                page_type="home",
                extracted_text=f"Newsletter {written(text_day)} in Berlin.",
                conference_url="https://example.com/event",
                html=html,
            )
        ]
        presence = assess_event_presence(
            pages,
            ["Berlin"],
            selected_months=(month_label(text_day), month_label(ld_day)),
        )
        self.assertEqual(presence.event_date, ld_day)

    def test_switzerland_allowlist_expanded(self) -> None:
        search_cities = get_cities("Switzerland")
        allow = get_city_allowlist("Switzerland")
        self.assertEqual(len(search_cities), 10)
        self.assertGreater(len(allow), 40)
        self.assertTrue({"Davos", "Zermatt", "Zürich"} <= set(allow))


if __name__ == "__main__":
    unittest.main()
