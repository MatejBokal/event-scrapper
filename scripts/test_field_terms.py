"""Each language's queries must use that language's word for the field.

Until this was fixed the German half of every Germany task used the English field word
("healthcare konferenz Berlin ..."), the IT field was searched as "security" in German (the old
substring match found "it" inside "security"), and five fields had no German word at all.
No network.

    python scripts/test_field_terms.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "poc"))

import listgen.runner  # noqa: E402,F401  (same import order as the real entry point)
from backend import config, query_builder  # noqa: E402
from backend.models import SearchParams  # noqa: E402
from backend.regions import get_field_term  # noqa: E402
from listgen import settings_loader  # noqa: E402

# The fields in listgen/settings.json and the German word each should get.
GERMAN = {
    "Healthcare": "Gesundheit",
    "Pharmaceuticals": "Pharma",
    "Security": "Sicherheit",
    "Cybersecurity": "Cybersicherheit",
    "IT": "IT",
    "AI": "KI",
    "Finance": "Finanzen",
    "Technology": "Technologie",
    "Cancer": "Krebs",
    "Bioinformatics": "Bioinformatik",
    "Engineering": "Ingenieurwesen",
}
Q1 = ("2027-01", "2027-02", "2027-03")


class FieldWords(unittest.TestCase):
    def test_every_settings_field_has_its_german_word(self) -> None:
        for field, expected in GERMAN.items():
            with self.subTest(field=field):
                self.assertEqual(get_field_term(field, "de"), expected)

    def test_english_always_uses_the_field_as_typed(self) -> None:
        for field in GERMAN:
            with self.subTest(field=field):
                self.assertEqual(get_field_term(field, "en"), field)
        self.assertEqual(get_field_term("  Healthcare ", "en"), "Healthcare")

    def test_it_is_not_searched_as_security(self) -> None:
        # the old test was `normalized in key`, and "it" is inside "security"
        self.assertEqual(get_field_term("IT", "de"), "IT")
        self.assertNotIn("sicherheit", get_field_term("IT", "de").lower())
        self.assertNotIn("security", get_field_term("IT", "fr").lower())

    def test_other_ways_of_writing_a_field_use_the_same_word(self) -> None:
        for written, expected in {
            "Digital Healthcare": "Gesundheit",
            "health": "Gesundheit",
            "Pharmaceutical": "Pharma",
            "Cyber Security": "Cybersicherheit",
            "cyber-security": "Cybersicherheit",
            "Healthcare IT": "Gesundheit",
            "Artificial Intelligence": "künstliche Intelligenz",
            "Information Technology": "Technologie",
            "AI in medicine": "KI",
        }.items():
            with self.subTest(written=written):
                self.assertEqual(get_field_term(written, "de"), expected)

    def test_a_field_or_language_without_a_word_is_searched_as_typed(self) -> None:
        self.assertEqual(get_field_term("Quantum Computing", "de"), "Quantum Computing")
        self.assertEqual(get_field_term("Finance", "fr"), "Finance")  # no French word yet
        self.assertEqual(get_field_term("", "de"), "")

    def test_words_that_merely_contain_a_field_name_do_not_match(self) -> None:
        self.assertEqual(get_field_term("Digital Ethics", "de"), "Digital Ethics")  # "it" is not a word here
        self.assertEqual(get_field_term("Maintenance", "de"), "Maintenance")  # "ai" is inside it


class QueriesPerLanguage(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = (config.MAX_QUERIES, query_builder.EXHAUSTIVE_QUERIES, dict(query_builder.EXTRA_EVENT_SYNONYMS))
        self._flags = (query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES, query_builder.INCLUDE_ORGANIZER_QUERIES)
        config.MAX_QUERIES = 1000
        query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES = True
        # the extra event words listgen/settings.json adds, so the counts match a real run
        query_builder.EXTRA_EVENT_SYNONYMS.clear()
        query_builder.EXTRA_EVENT_SYNONYMS.update(
            {
                "en": ["meeting", "seminar", "workshop"],
                "de": ["konferenz", "kongress", "symposium", "messe", "veranstaltung", "tagung"],
            }
        )
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        config.MAX_QUERIES, query_builder.EXHAUSTIVE_QUERIES = self._saved[0], self._saved[1]
        query_builder.EXTRA_EVENT_SYNONYMS.clear()
        query_builder.EXTRA_EVENT_SYNONYMS.update(self._saved[2])
        query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES, query_builder.INCLUDE_ORGANIZER_QUERIES = self._flags

    def _queries(self, field: str, region: str = "Germany", exhaustive: bool = True) -> list[str]:
        query_builder.EXHAUSTIVE_QUERIES = exhaustive
        return query_builder.build_queries(
            SearchParams(field=field, region=region, selected_months=Q1, target_city="Berlin")
        )

    def test_english_queries_use_the_typed_word_and_german_ones_the_german_word_first(self) -> None:
        for field, german in GERMAN.items():
            with self.subTest(field=field):
                queries = self._queries(field)
                english, rest = queries[:36], queries[36:]  # English first; 36 per language pack
                self.assertTrue(all(q.startswith(field + " ") for q in english), english[:3])
                native = [q for q in rest if q.startswith(german + " ")]
                # 28, but 27 when the German word is the English one (IT): the year-only
                # "symposium" query is then a repeat of an English one and is dropped
                expected = 27 if german.casefold() == field.casefold() else 28
                self.assertEqual(len(native), expected, native[:3])
                self.assertEqual(rest[:expected], native)  # the native-word block comes first

    def test_german_is_also_searched_with_the_english_field_word(self) -> None:
        for field, german in GERMAN.items():
            if german.casefold() == field.casefold():
                continue
            with self.subTest(field=field):
                queries = self._queries(field)
                typed_german = [q for q in queries[36:] if q.startswith(field + " ")]
                self.assertEqual(len(typed_german), 27)  # 28, minus the year-only "symposium" one that the English block already has
                self.assertIn(f"{field} konferenz Berlin Januar 2027", queries)
                self.assertIn(f"{field} Veranstalter Berlin 2027", queries)
                self.assertEqual(len(queries), 91)

    def test_a_field_whose_german_word_is_the_english_one_gets_no_duplicate_block(self) -> None:
        queries = self._queries("IT")
        self.assertEqual(len(queries), 63)
        self.assertTrue(all(q.startswith("IT ") for q in queries))

    def test_the_english_field_word_can_be_switched_off(self) -> None:
        query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES = False
        queries = self._queries("Healthcare")
        self.assertEqual(len(queries), 64)
        self.assertEqual(sum(q.startswith("Healthcare ") for q in queries), 36)
        self.assertEqual(sum(q.startswith("Gesundheit ") for q in queries), 28)

    def test_the_setting_switches_it_and_defaults_to_on(self) -> None:
        settings_loader._apply_query_mode({"search": {"english_field_word_in_native_queries": False}})
        self.assertFalse(query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES)
        settings_loader._apply_query_mode({"search": {}})
        self.assertTrue(query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES)
        settings_loader._apply_query_mode({"search": {"english_field_word_in_native_queries": True}})
        self.assertTrue(query_builder.ENGLISH_FIELD_WORD_IN_NATIVE_QUERIES)

    def test_it_german_queries_are_about_it_not_security(self) -> None:
        queries = self._queries("IT")
        self.assertFalse([q for q in queries if "security" in q.lower() or "sicherheit" in q.lower()])
        self.assertIn("IT konferenz Berlin Januar 2027", queries)

    def test_each_language_of_a_three_language_country_gets_its_own_word_and_the_typed_one(self) -> None:
        # Switzerland searches English, German and French; the old code used one word for both
        # non-English languages.
        queries = self._queries("Healthcare", region="Switzerland")
        self.assertTrue([q for q in queries if q.startswith("Gesundheit ")])
        self.assertTrue([q for q in queries if q.startswith("santé ")])
        self.assertTrue([q for q in queries if q.startswith("Healthcare ") and "konferenz" in q])
        self.assertFalse([q for q in queries if q.startswith("healthcare ")])

    def test_sampled_mode_uses_both_words_too(self) -> None:
        queries = self._queries("Healthcare", exhaustive=False)
        self.assertTrue([q for q in queries if q.startswith("Gesundheit ")])
        self.assertTrue([q for q in queries if q.startswith("Healthcare ") and "konferenz" in q])
        self.assertFalse([q for q in queries if q.startswith("healthcare ")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
