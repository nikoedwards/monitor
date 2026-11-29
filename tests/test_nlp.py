import sqlite3
import unittest

from server.db import _repair_legacy_sentiment_false_positives
from server.nlp import analyze_text


class NlpTests(unittest.TestCase):
    def test_spanish_promotional_copy_is_not_negative_or_ads(self):
        text = (
            "Si ya conoces Plaud por sus grabadoras con IA, Plaud Note Pro y "
            "Plaud NotePin S, Plaud One es el siguiente paso. Descubre ..."
        )

        result = analyze_text(text)

        self.assertEqual("neutral", result["sentiment"])
        self.assertEqual([], result["sentiment_explanation"]["negative_terms"])
        self.assertNotIn("ads", result["topics"])

    def test_english_negative_words_still_match_as_words(self):
        result = analyze_text("This is a bad ad")

        self.assertEqual("negative", result["sentiment"])
        self.assertIn("bad", result["sentiment_explanation"]["negative_terms"])
        self.assertIn("ads", result["topics"])

    def test_product_failure_evidence_excludes_stopping_a_manual_task(self):
        result = analyze_text("We stopped typing notes. The device stopped recording.")
        self.assertEqual("negative", result["sentiment"])
        self.assertEqual(["The device stopped recording."], result["sentiment_explanation"]["evidence"])

    def test_audience_question_and_actual_request_can_coexist(self):
        pitch = "Do you need a secretary for meetings?"
        self.assertEqual("observation", analyze_text(pitch)["intent"])
        self.assertEqual("request", analyze_text(pitch + " We need offline recording.")["intent"])

    def test_invalid_first_occurrence_does_not_hide_a_valid_word(self):
        result = analyze_text("badger, bad. great2, but not great.")
        explanation = result["sentiment_explanation"]
        self.assertEqual(["bad"], explanation["negative_terms"])
        self.assertEqual(["great"], explanation["positive_terms"])
        self.assertEqual(["not"], explanation["negation_terms"])

    def test_repairs_existing_false_positive_sentiment(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.execute(
            "CREATE TABLE records (id TEXT PRIMARY KEY, title TEXT, body TEXT, sentiment TEXT, sentiment_score REAL, intent TEXT, topics_json TEXT)"
        )
        conn.execute(
            "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "spanish-ad",
                "",
                "Si ya conoces Plaud por sus grabadoras con IA, Plaud One es el siguiente paso.",
                "negative",
                -0.3333,
                "observation",
                '["ads"]',
            ),
        )

        _repair_legacy_sentiment_false_positives(conn)
        row = conn.execute("SELECT * FROM records WHERE id = 'spanish-ad'").fetchone()

        self.assertEqual("neutral", row["sentiment"])
        self.assertEqual("observation", row["intent"])
        self.assertEqual("[]", row["topics_json"])


if __name__ == "__main__":
    unittest.main()
