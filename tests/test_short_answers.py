"""call-coach#14: short answers and answers whose scope is only implied by the question are credited, while a
reply that names a different timeframe or event still does not count. All text here is made up."""

import unittest

from callcoach.jev import JevClient, apply_final_scores, apply_scores, thresholds
from callcoach.questions import Followup

LIMITS = thresholds()


def asked(text="How many workshops did you run last year?"):
    item = Followup(text=text, key_="f1", asked_live=True)
    item.asked = True
    return item


class ScopeBarTests(unittest.TestCase):
    def test_a_bare_number_with_implied_scope_ticks(self):
        item = asked()
        # "Eight." scores clearly as an answer; Jev is less sure of its scope, since it names no year.
        apply_scores(
            [item], {"f1": (0.75, None), "f1/scope": (0.7, None)}, {"f1": "a"}, LIMITS
        )
        self.assertTrue(item.answered)  # before the fix: blocked by the 0.9 scope bar

    def test_a_reply_about_a_different_timeframe_still_does_not_tick(self):
        item = asked()
        apply_scores(
            [item], {"f1": (0.9, None), "f1/scope": (0.1, None)}, {"f1": "a"}, LIMITS
        )
        self.assertFalse(item.answered)

    def test_at_stop_the_same_bar_applies(self):
        item = asked()
        own = {"f1": (0.6, None), "f1/scope": (0.65, None)}
        apply_final_scores([item], own, LIMITS, inside=own)
        self.assertTrue(item.answered)
        other = asked()
        apply_final_scores(
            [other], {"f1": (0.9, None), "f1/scope": (0.2, None)}, LIMITS
        )
        self.assertFalse(other.answered)


class ShortAnswerWordingTests(unittest.TestCase):
    def test_every_answer_question_says_a_short_reply_counts(self):
        instructions = JevClient._score_questions(asked(), with_fit=False, any_ask=True)
        for name in ("af1", "sf1"):
            self.assertIn("A short reply counts", instructions[name]["instructions"])
        self.assertIn(
            "unless it names a different timeframe", instructions["vf1"]["instructions"]
        )


if __name__ == "__main__":
    unittest.main()
