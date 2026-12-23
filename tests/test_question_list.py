"""The question list carries sub-items and notes. Synthetic questions only."""

import unittest
from pathlib import Path

from callcoach import app
from callcoach.jev import JevClient
from callcoach.questions import parse_questions

FILE = """
# Interview
## Opening
Open with care.
1. What would make next quarter a win?
   - and who owns it?
    ```
    If vague: ask for one number.
    ```
2. How sure are you of that, from 1 to 10?
"""


class QuestionListTests(unittest.TestCase):
    def test_the_list_payload_has_parts_and_notes_and_not_the_opening_line(self):
        s = app.Session()
        app.session = s
        parsed = parse_questions(FILE)
        s.questions = parsed.questions
        first = parsed.questions[0]
        self.assertEqual(
            first.text, "What would make next quarter a win?; and who owns it?"
        )
        row = s.snapshot(with_transcript=False, with_review=False)["questions"][0]
        self.assertEqual(
            row["parts"], ["What would make next quarter a win?", "and who owns it?"]
        )
        self.assertEqual(row["notes"], ["If vague: ask for one number."])
        self.assertNotIn("intro", row)
        self.assertNotIn("Open with care.", row["text"])
        second = s.snapshot(with_transcript=False, with_review=False)["questions"][1]
        self.assertEqual(second["notes"], [])
        self.assertEqual(len(second["parts"]), 1)
        sent = JevClient._score_questions(first, True)
        self.assertNotIn("If vague", str(sent))

    def test_the_page_keeps_notes_open_by_question_number_and_lists_sub_items(self):
        page = (
            Path(__file__)
            .resolve()
            .parents[1]
            .joinpath("callcoach/static/index.html")
            .read_text()
        )
        self.assertIn("const notesOpen = new Map()", page)
        self.assertIn("notesOpen.get(item.number)", page)
        self.assertIn("notesOpen.set(item.number, notes.open)", page)
        self.assertIn('el("summary", "", "Your notes")', page)
        self.assertIn('el("ul", "parts")', page)
        self.assertIn(
            "The question list shows those notes collapsed.",
            Path(__file__).resolve().parents[1].joinpath("README.md").read_text(),
        )
