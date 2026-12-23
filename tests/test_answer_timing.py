"""call-coach#19: an answer said before a question was asked never ticks it during the call, and the Stop
pass labels an answer it credits from elsewhere in the call. All transcript text here is made up."""

import unittest

from callcoach import app

from .test_core import FakeJev, line
from .test_scoring_cache import Scripted, session


class AnswerIn(FakeJev):
    """At Stop, question 3 scores 0.99 on any request that includes the given line, else 0.1."""

    def __init__(self, line_id):
        super().__init__()
        self.line_id = line_id

    async def score(self, lines, items, **k):
        hit = 0.99 if self.line_id in [l["id"] for l in lines] else 0.1
        return {i.key: (hit if i.key == "3" else 0.1, None) for i in items}


class AnswerBeforeQuestionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        app.jev = None

    def call(self):
        s = session()
        # Question 1 is answered; then question 3 is asked; Them's next words are about something else.
        s.lines = [
            line(0, "You", "Who decides who goes, you or your team leaders?"),
            line(1, "Them", "I decide, every single time."),
            line(2, "You", "Who should be in the room for the planning day?"),
            line(3, "Them", "Let me think about the weather first."),
        ]
        app.mark_asked("1", s.lines[0])
        app.mark_asked("3", s.lines[2])
        return s

    def test_the_previous_answer_is_not_evidence_for_the_next_question(self):
        s = self.call()
        q3 = s.questions[2]
        ids = [
            l["id"] for l in app.evidence_lines(app.stretch_start(q3), q3.stretch_end)
        ]
        self.assertEqual(
            ids, [2, 3]
        )  # before the fix: [1, 2, 3], the answer to question 1 included

    def test_the_interviewers_own_lead_in_is_kept(self):
        s = self.call()
        s.lines.insert(2, line(2, "You", "Okay, next one."))
        for n, l in enumerate(s.lines):
            l["id"] = n
        app.mark_asked("3", s.lines[3])
        q3 = s.questions[2]
        self.assertEqual(
            [
                l["id"]
                for l in app.evidence_lines(app.stretch_start(q3), q3.stretch_end)
            ],
            [2, 3, 4],
        )

    async def test_no_live_tick_from_an_answer_given_just_before_the_question(self):
        s = self.call()
        # Jev reads line 1 as an answer to anything it is sent with; without line 1 there is no answer.
        app.jev = jev = Scripted(lambda name: 0.99 if name.startswith("a") else 0.1)
        jev.needs_line = 1
        for now in (100.0, 112.0, 124.0, 136.0):
            await app.score_pass(now=now)
        self.assertTrue(
            s.questions[0].answered
        )  # question 1's own stretch holds its answer
        self.assertFalse(
            s.questions[2].answered
        )  # before the fix: ticked on question 1's answer

    async def test_stop_credits_an_earlier_answer_and_labels_it(self):
        s = self.call()
        app.jev = AnswerIn(1)
        await app.final_scores()
        q3 = s.questions[2]
        self.assertEqual(
            q3.status, "open"
        )  # the earlier answer is outside question 3's own window
        self.assertTrue(q3.early_answer)
        self.assertNotIn(1, q3.decision_lines)

    async def test_stop_keeps_the_plain_label_for_an_answer_in_its_own_stretch(self):
        s = self.call()
        app.jev = AnswerIn(3)
        await app.final_scores()
        self.assertEqual(s.questions[2].decided_by, "jev at stop")


if __name__ == "__main__":
    unittest.main()
