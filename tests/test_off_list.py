"""Off-list items: record a question only, with the lead-in removed. Synthetic turns only."""

import unittest

from callcoach import app
from callcoach.jev import LineCheck

from .test_core import FakeJev, fresh_session, line

LEAD = (
    "So we talked a lot about hiring last time, and I was thinking about that, "
    "so what would make next quarter a win?"
)


class ExtractTests(unittest.TestCase):
    def test_a_statement_a_framing_remark_and_a_cut_half_sentence_record_nothing(self):
        self.assertIsNone(app.off_list_question("We grew four times last year."))
        self.assertIsNone(
            app.off_list_question(
                "So we talked a lot about hiring last time, and I was thinking about that."
            )
        )
        self.assertIsNone(app.off_list_question("What would make next quarter"))
        self.assertIsNone(app.off_list_question("But is it on..."))
        self.assertIsNone(app.off_list_question("That's what makes it..."))

    def test_a_long_lead_in_is_trimmed_to_the_question(self):
        self.assertEqual(
            app.off_list_question(LEAD), "What would make next quarter a win?"
        )

    def test_a_tag_on_a_statement_and_a_wondering_remark_record_nothing(self):
        self.assertIsNone(
            app.off_list_question(
                "Okay, but it comes down to a weak hire that you kept too long, right?"
            )
        )
        self.assertIsNone(
            app.off_list_question("I'm wondering if the review should be moved up.")
        )

    def test_two_questions_are_kept_and_a_cut_fragment_is_dropped(self):
        self.assertEqual(
            app.off_list_question(
                "Okay. So is there enough work to drive sales right now? Is the new hire too busy?"
            ),
            "Is there enough work to drive sales right now? Is the new hire too busy?",
        )
        self.assertEqual(
            app.off_list_question("But is it on... Was that a finance decision?"),
            "Was that a finance decision?",
        )
        self.assertEqual(
            app.off_list_question(
                "Is it because the offer is easier? That's what makes it..."
            ),
            "Is it because the offer is easier?",
        )


class RecordTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s = fresh_session()

    async def asyncTearDown(self):
        app.jev = None

    async def review(self, text, **scores):
        app.jev = FakeJev(
            interviewer=LineCheck(
                is_question=0.95, match=None, substantive=0.95, **scores
            )
        )
        self.s.lines = [line(0, "You", text)]
        await app.review_line(self.s.lines[0])

    async def test_a_lead_in_records_the_question_and_leaves_the_transcript_whole(self):
        await self.review(LEAD)
        self.assertEqual(
            [item.text for item in self.s.loose],
            ["What would make next quarter a win?"],
        )
        self.assertEqual(self.s.lines[0]["text"], LEAD)
        self.assertEqual(self.s.lines[0]["off_list"], "f1")
        self.assertEqual(self.s.state, "listening")

    async def test_a_statement_records_nothing_even_when_the_check_calls_it_substantive(
        self,
    ):
        await self.review("We grew four times last year and the team is tired.")
        self.assertEqual(self.s.loose, [])
        self.assertNotIn("off_list", self.s.lines[0])

    async def test_a_framing_remark_and_a_cut_half_sentence_record_nothing(self):
        await self.review(
            "So we talked a lot about hiring last time, and I was thinking about that."
        )
        self.assertEqual(self.s.loose, [])
        await self.review("What would make next")
        self.assertEqual(self.s.loose, [])


if __name__ == "__main__":
    unittest.main()
