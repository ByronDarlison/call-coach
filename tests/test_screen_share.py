"""A shared screen asks for a hand tick. It never ticks and never stops the call."""

import unittest

from callcoach import app
from callcoach.questions import parse_questions

NOTICE_7 = (
    "They are sharing their screen. If it answered question 7 "
    "(What would make next quarter a win?), tick it by hand."
)
NOTICE_8 = (
    "They are sharing their screen. If it answered question 8 "
    "(How sure are you of that, from 1 to 10?), tick it by hand."
)


class ScreenShareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s = app.Session()
        app.session = self.s
        app.jev = None
        self.s.questions = parse_questions(
            "1. What would make next quarter a win?\n2. How sure are you of that, from 1 to 10?\n"
        ).questions
        self.s.questions[0].number = 7
        self.s.questions[1].number = 8
        self.s.state = "listening"
        self._schedule = app.schedule_review
        app.schedule_review = lambda *args, **kwargs: None

    def tearDown(self):
        app.schedule_review = self._schedule
        app.jev = None

    def ask(self, number: int, line_id: int) -> None:
        question = next(q for q in self.s.questions if q.number == number)
        question.asked = True
        self.s.asked.append(app.AskEvent(line_id, question.key, True))

    def test_the_notice_uses_the_exact_words_once_and_does_not_tick(self):
        self.ask(7, 1)
        self.assertTrue(app.maybe_screen_share_notice("I am sharing my screen now."))
        self.assertEqual(self.s.notices[-1]["text"], NOTICE_7)
        question = self.s.questions[0]
        self.assertEqual(question.status, "open")
        self.assertFalse(question.answered)
        self.assertTrue(question.asked)
        self.assertEqual(self.s.state, "listening")
        self.assertFalse(app.maybe_screen_share_notice("Let me share the document."))
        self.assertEqual(len(self.s.notices), 1)

    def test_a_mention_of_a_screen_without_sharing_is_ignored(self):
        self.ask(7, 1)
        self.assertFalse(
            app.maybe_screen_share_notice("The screen in the room is large.")
        )
        self.assertEqual(self.s.notices, [])

    def test_no_notice_when_no_asked_question_is_still_open(self):
        self.assertFalse(app.maybe_screen_share_notice("I am sharing my screen."))
        self.ask(7, 1)
        self.s.questions[0].decide("answered", "jev")
        self.assertFalse(app.maybe_screen_share_notice("I am sharing my screen."))
        self.assertEqual(self.s.notices, [])

    async def test_only_the_other_person_names_the_latest_open_question_and_the_call_keeps_running(
        self,
    ):
        self.ask(7, 1)
        await app.commit_segment(app.Segment("You", "I am sharing my screen.", 1, 2))
        self.assertEqual(self.s.notices, [])
        self.assertEqual(self.s.state, "listening")
        await app.commit_segment(app.Segment("Them", "I am sharing my screen.", 3, 4))
        self.assertEqual(self.s.notices[-1]["text"], NOTICE_7)
        self.s.questions[0].decide("answered", "you")
        self.ask(8, 5)
        await app.commit_segment(
            app.Segment("Them", "I'll share my screen again.", 6, 7)
        )
        self.assertEqual(self.s.notices[-1]["text"], NOTICE_8)
        self.assertEqual(len(self.s.notices), 2)
        self.assertEqual(self.s.questions[1].status, "open")
        self.assertFalse(self.s.questions[1].answered)
        self.assertTrue(self.s.questions[1].asked)
        self.assertEqual(self.s.state, "listening")
