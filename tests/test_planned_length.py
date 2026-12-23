"""Planned length: the header clock and the one Closing nudge. Synthetic questions only."""

import unittest

from callcoach import app
from callcoach.questions import parse_questions

PLANNED = "\n".join(
    [
        "Length: 60 minutes",
        "# Interview",
        "## Opening",
        "1. How did the year start?",
        *[f"{n}. Earlier question {n}?" for n in range(2, 14)],
        "## Closing",
        "14. What is one thing you will do before we next talk?",
        "15. How sure are you of that, from 1 to 10?",
    ]
)
NUDGE = (
    "About 10 minutes left: move to Closing. Still open: "
    "14. What is one thing you will do before we next talk? "
    "15. How sure are you of that, from 1 to 10?"
)


class PlannedLengthParseTests(unittest.TestCase):
    def test_length_is_kept_and_is_not_a_question_or_an_opening_line(self):
        parsed = parse_questions(
            "Length: 60 minutes\n# Interview\n## Closing\nOpen with care.\n1. What will you do?\n"
        )
        self.assertEqual(parsed.planned_minutes, 60)
        self.assertEqual([q.text for q in parsed.questions], ["What will you do?"])
        self.assertEqual(parsed.questions[0].intro, ["Open with care."])
        self.assertIsNone(
            parse_questions("# Interview\n1. What will you do?\n").planned_minutes
        )

    def test_other_length_wordings_and_a_bad_length_is_rejected(self):
        self.assertEqual(
            parse_questions(
                "Planned length: 45 min\n1. What will you do?\n"
            ).planned_minutes,
            45,
        )
        self.assertEqual(
            parse_questions("Length: 30\n1. What will you do?\n").planned_minutes, 30
        )
        with self.assertRaises(ValueError):
            parse_questions("Length: 0\n1. What will you do?\n")
        with self.assertRaises(ValueError):
            parse_questions(
                "Length: 60 minutes\nLength: 30 minutes\n1. What will you do?\n"
            )


class ClosingNudgeTests(unittest.TestCase):
    def setUp(self):
        self.s = app.Session()
        app.session = self.s
        parsed = parse_questions(PLANNED)
        self.s.questions = parsed.questions
        self.s.planned_minutes = parsed.planned_minutes
        self.s.state = "listening"
        self.s.replay_clock = 0

    def test_clock_shows_elapsed_and_remaining_only_while_a_planned_call_runs(self):
        self.s.replay_clock = 23 * 60 + 30
        self.assertEqual(
            app.clock_view(), {"text": "23 min in · 37 min left", "warn": False}
        )
        self.s.replay_clock = 50 * 60
        self.assertEqual(
            app.clock_view(), {"text": "50 min in · 10 min left", "warn": True}
        )
        self.s.replay_clock = 65 * 60
        self.assertEqual(
            app.clock_view(), {"text": "65 min in · 5 min over", "warn": True}
        )
        self.s.state = "idle"
        self.assertIsNone(app.clock_view())
        self.s.state = "listening"
        self.s.planned_minutes = None
        self.s.replay_clock = 55 * 60
        self.assertIsNone(app.clock_view())

    def test_the_nudge_fires_once_at_ten_minutes_names_closing_and_leaves_the_call_running(
        self,
    ):
        self.s.replay_clock = 49 * 60 + 59
        self.assertFalse(app.maybe_closing_nudge())
        self.assertEqual(self.s.notices, [])
        self.s.replay_clock = 50 * 60
        self.assertTrue(app.maybe_closing_nudge())
        self.assertEqual(self.s.notices[-1]["text"], NUDGE)
        self.assertEqual(self.s.state, "listening")
        self.s.replay_clock = 55 * 60
        self.assertFalse(app.maybe_closing_nudge())
        self.assertEqual(len(self.s.notices), 1)

    def test_no_nudge_without_a_planned_length_or_when_closing_has_nothing_open(self):
        self.s.planned_minutes = None
        self.s.replay_clock = 55 * 60
        self.assertFalse(app.maybe_closing_nudge())
        self.assertEqual(self.s.notices, [])
        self.s.planned_minutes = 60
        for q in self.s.questions:
            if q.section == "Closing":
                q.status = "answered"
        self.s.replay_clock = 50 * 60
        self.assertTrue(app.maybe_closing_nudge())
        self.assertEqual(
            self.s.notices[-1]["text"], "About 10 minutes left: move to Closing"
        )
        self.assertEqual(self.s.state, "listening")

    def test_a_file_with_no_sections_names_no_questions(self):
        self.s.questions = parse_questions(
            "Length: 60 minutes\n1. What will you do?\n"
        ).questions
        self.s.replay_clock = 50 * 60
        self.assertTrue(app.maybe_closing_nudge())
        self.assertEqual(
            self.s.notices[-1]["text"], "About 10 minutes left: move to Closing"
        )

    def test_a_quiet_call_publishes_a_new_minute_once(self):
        self.s.replay_clock = 23 * 60
        self.assertTrue(app.note_clock_minute())
        self.assertFalse(app.note_clock_minute())
        self.s.replay_clock = 24 * 60
        self.assertTrue(app.note_clock_minute())
        self.assertEqual(
            self.s.snapshot(with_transcript=False)["clock"]["text"],
            "24 min in · 36 min left",
        )


if __name__ == "__main__":
    unittest.main()
