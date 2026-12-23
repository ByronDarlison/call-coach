"""Neutral examples from two answer-completion failure classes. No client evidence."""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from callcoach import app
from callcoach.jev import (
    ANSWER_SCOPE,
    JevClient,
    apply_final_scores,
    apply_scores,
    thresholds,
)
from callcoach.questions import parse_questions

from .test_core import FakeJev, fresh_session, line


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    async def score(
        self,
        question,
        answer,
        scope,
        *,
        final=False,
        only=None,
        floor=None,
        dialogue=None,
    ):
        seen = []

        def reply(request):
            body = json.loads(request.content)
            seen.append(body)
            answers = {
                name: {"noul": scope if name.startswith("v") else 0.99}
                for name in body["questions"]
            }
            return httpx.Response(
                200, json={"answers": answers, "usage": {"input_tokens": 1}}
            )

        with patch.dict(os.environ, {"CC_TEST_KEY": "test-placeholder"}):
            client = JevClient({"api_key_env": "CC_TEST_KEY"})
        await client.client.aclose()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        q = parse_questions("- " + question).questions[0]
        q.asked = True
        q.review_after = floor
        dialogue = dialogue or [("Them", "The old answer was 12."), ("Them", answer)]
        lines = [
            line(index, speaker, text) for index, (speaker, text) in enumerate(dialogue)
        ]
        try:
            scores = await client.score(
                lines, [q], with_fit=False, any_ask=final, only=only
            )
            if final:
                apply_final_scores([q], scores, thresholds(), inside=scores)
            else:
                apply_scores([q], scores, {"1": "new"}, thresholds())
            return q, seen, scores
        finally:
            await client.client.aclose()

    async def test_wrong_timeframe_or_event_cannot_tick_even_with_high_answer_score(
        self,
    ):
        for question, answer in [
            (
                "What is current staffing by function?",
                "Next quarter support will have five people.",
            ),
            (
                "When will the new operating structure be in place?",
                "I will deliver the plan on Thursday.",
            ),
        ]:
            for final in [False, True]:
                q, seen, _ = await self.score(question, answer, 0.1, final=final)
                self.assertFalse(q.answered)
                self.assertIn(ANSWER_SCOPE, seen[0]["questions"]["v1"]["instructions"])
                self.assertIn(ANSWER_SCOPE, seen[0]["questions"]["a1"]["instructions"])
                if final:
                    self.assertIn(
                        ANSWER_SCOPE, seen[0]["questions"]["s1"]["instructions"]
                    )

    async def test_matching_answer_still_ticks(self):
        q, _, _ = await self.score(
            "What is current staffing by function?",
            "Currently support has five people.",
            0.99,
        )
        self.assertTrue(q.answered)

    async def test_outreach_does_not_satisfy_a_conversation_count_even_with_high_scores(
        self,
    ):
        question = "How many prospects have you spoken with?"
        cases = [
            [("You", "How many prospects did you reach?"), ("Them", "Twenty people.")],
            [("You", question), ("Them", "Twelve emails.")],
            [("You", question), ("Them", "Four calls scheduled.")],
            [("You", question), ("Them", "Six. That's messages I sent.")],
            [("You", question), ("Them", "Two people replied.")],
            [("You", question), ("Them", "Twenty three emails.")],
            [("You", question), ("Them", "Twelve hundred messages.")],
            [("You", question), ("Them", "We had four scheduled calls.")],
            [("You", question), ("Them", "We had four calls booked.")],
        ]
        for dialogue in cases:
            for final in (False, True):
                with self.subTest(dialogue=dialogue, final=final):
                    item, requests, _ = await self.score(
                        question, "", 0.99, final=final, dialogue=dialogue
                    )
                    self.assertFalse(item.answered)
                    self.assertIn(
                        "Outreach, messages",
                        requests[0]["questions"]["v1"]["instructions"],
                    )
                    if final:
                        self.assertIn(
                            "Outreach, messages",
                            requests[0]["questions"]["s1"]["instructions"],
                        )

    async def test_bare_conversation_count_is_accepted_after_a_conversation_ask(self):
        question = "How many prospects have you spoken with?"
        dialogue = [
            ("You", "How many prospects did you reach?"),
            ("Them", "I reached sixty."),
            ("You", "How many have you spoken to?"),
            ("Them", "I would say four and a half."),
        ]
        for final in (False, True):
            item, _, _ = await self.score(
                question, "", 0.99, final=final, dialogue=dialogue
            )
            self.assertTrue(item.answered)
        for answer in (
            "We spoke with five prospects.",
            "Four customer conversations.",
            "I reached twenty people and spoke with four.",
        ):
            item, _, _ = await self.score(question, answer, 0.99)
            self.assertTrue(item.answered)

    async def test_outreach_count_still_answers_an_outreach_question(self):
        item, _, _ = await self.score(
            "How many prospects did you reach?", "I reached forty.", 0.99
        )
        self.assertTrue(item.answered)

    async def test_retry_always_rechecks_scope(self):
        q, seen, _ = await self.score(
            "When will the work finish?",
            "The plan arrives Thursday.",
            0.1,
            only={"a1", "v1"},
        )
        self.assertEqual(set(seen[0]["questions"]), {"a1", "v1"})
        self.assertFalse(q.answered)

    async def test_scope_failure_keeps_answer_unknown(self):
        q, _, scores = await self.score("When?", "Thursday.", None)
        self.assertFalse(q.answered)
        self.assertIsNone(scores["1/scope"][0])

    async def test_reopened_question_excludes_superseded_evidence_at_stop(self):
        _, seen, _ = await self.score(
            "How many people?",
            "Actually we have not decided.",
            0.1,
            final=True,
            floor=1,
        )
        turns = json.loads(seen[0]["state"].split("\n\n", 1)[1])["turns"]
        self.assertEqual([t["id"] for t in turns], [1])


class ReconsiderFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s = fresh_session()
        self.s.questions = parse_questions(
            "- How many support staff?\n- When will the move finish?"
        ).questions
        self.s.lines = [
            line(0, "You", "How many support staff?"),
            line(1, "Them", "Five."),
        ]
        self.q = self.s.questions[0]
        self.q.decide("answered", "jev", 0.99)
        self.q.decision_lines = [0, 1]
        self.q.high_passes = 2
        self.q.counted_revs = ["old"]
        self.q.pass_lines = [[0, 1]]
        self.q.best_score = 0.99
        self.later(
            "Actually five was a forecast. We have not decided current staffing."
        )

        class Checker(FakeJev):
            score_value = 0.99
            checks = 0

            async def contradiction(me, item, accepted, later):
                me.checks += 1
                return me.score_value

        self.checker = app.jev = Checker()

    def later(self, text, **extra):
        self.s.lines.append(line(len(self.s.lines), "Them", text, **extra))

    async def asyncTearDown(self):
        app.jev = None


class ReconsiderTests(ReconsiderFixture):
    async def test_live_reopens_and_clears_stale_evidence(self):
        await app.score_pass(now=0)
        self.assertEqual(self.q.status, "open")
        self.assertEqual(self.q.review_after, 2)
        self.assertEqual(self.q.high_passes, 0)
        self.assertEqual(self.q.counted_revs, [])
        self.assertEqual(self.q.decision_lines, [])
        self.assertEqual(self.q.best_score, 0)
        self.assertEqual(self.q.record()["review_after"], 2)
        restored = app.item_from_record(self.q.record(), type(self.q))
        self.assertEqual(restored.review_after, 2)

    async def test_all_answered_questions_are_still_reconsidered(self):
        other = self.s.questions[1]
        other.decide("answered", "you")
        self.assertFalse(app.open_items())
        self.assertTrue(await app.score_pass(now=0))
        self.assertEqual(self.q.status, "open")
        self.assertTrue(other.answered)

    async def test_unrelated_later_answer_keeps_tick_and_is_not_rechecked(self):
        self.checker.score_value = 0.02
        self.assertFalse(await app.reconsider_answers())
        self.assertFalse(await app.reconsider_answers())
        self.assertTrue(self.q.answered)
        self.assertEqual(self.checker.checks, 1)

    async def test_manual_and_hand_tick_decisions_are_untouched(self):
        for by in ["you", "ai"]:
            self.q.decide("answered", by)
            self.assertFalse(await app.reconsider_answers())
            self.assertTrue(self.q.answered)
        self.q.decide("answered", "jev")
        self.q.text += " (Tick by hand.)"
        self.assertFalse(await app.reconsider_answers())
        self.assertEqual(self.checker.checks, 0)

    async def test_failed_check_is_retried_without_reopening(self):
        self.checker.score_value = None
        self.assertFalse(await app.reconsider_answers())
        self.assertTrue(self.q.answered)
        self.checker.score_value = 0.99
        self.assertTrue(await app.reconsider_answers())
        self.assertEqual(self.checker.checks, 2)

    async def test_unsafe_speech_cannot_reopen_an_answer(self):
        self.s.lines[2]["screened"] = False
        self.assertFalse(await app.reconsider_answers())
        self.assertTrue(self.q.answered)

    async def test_manual_decision_during_check_is_preserved(self):
        async def checking(*args):
            self.q.decide("answered", "you")
            return 0.99

        self.checker.contradiction = checking
        self.assertFalse(await app.reconsider_answers())
        self.assertEqual(self.q.decided_by, "you")

    async def test_stop_reconsiders_before_final_scoring(self):
        await app.final_scores(timeout=1)
        self.assertFalse(self.q.answered)
        self.assertEqual(self.q.review_after, 2)

    async def test_stop_timeout_reports_incomplete_review(self):
        async def slow(*args):
            await asyncio.sleep(10)

        self.checker.contradiction = slow
        self.assertIn("timed out", await app.final_scores(timeout=0.001))
        self.assertTrue(self.q.answered)


class ReconsiderEdgeTests(ReconsiderFixture):
    async def test_stop_drains_backlog_beyond_one_review_window(self):
        self.s.lines = self.s.lines[:2]
        for _ in range(45):
            self.later("Another department has a team lunch.")
        self.later("Correction: current support staffing is undecided.")

        async def checker(item, accepted, later):
            return 0.99 if any("Correction:" in l["text"] for l in later) else 0.01

        self.checker.contradiction = checker
        self.assertIsNone(await app.final_scores(timeout=1))
        self.assertFalse(self.q.answered)
        self.assertEqual(self.q.review_after, 47)

    async def test_pending_screening_blocks_cursor_advance(self):
        self.s.lines[2]["screened"] = False
        self.later("Different topic: lunch is on Tuesday.")
        self.assertFalse(await app.reconsider_answers())
        self.assertEqual(self.checker.checks, 0)
        self.s.lines[2]["screened"] = True
        self.assertTrue(await app.reconsider_answers())

    async def test_precise_correction_turn_retains_complete_replacement_answer(self):
        self.later("Thanks for clarifying.")

        async def checker(*args):
            return {"score": 0.99, "line_id": 2}

        self.checker.contradiction = checker
        self.assertTrue(await app.reconsider_answers())
        self.assertEqual(self.q.review_after, 2)
        self.q.asked_line, self.q.stretch_end = 0, 2
        groups = app.stretch_groups([self.q])
        self.assertEqual(
            [l["id"] for lines, _ in groups.values() for l in lines], [2, 3]
        )

    async def test_closed_stretch_can_accept_a_later_correct_answer_live(self):
        app.mark_asked("1", self.s.lines[0])
        self.later("Another question?")
        app.mark_asked("2", self.s.lines[-1])
        await app.reconsider_answers()
        self.later("Current support has three staff.")

        async def score(lines, items, **kwargs):
            return {
                key: value
                for i in items
                for key, value in [
                    (
                        i.key,
                        (
                            0.99
                            if any("three staff" in l["text"] for l in lines)
                            else 0.1,
                            None,
                        ),
                    ),
                    (i.key + "/scope", (1.0, None)),
                ]
            }

        self.checker.score = score
        await app.score_pass(now=100)
        self.assertTrue(self.q.answered)


class InstructionLimitTests(unittest.TestCase):
    def test_valid_unicode_question_fits_all_instruction_limits(self):
        from callcoach.jev import MAX_INSTRUCTION_UNITS, utf16_units

        q = parse_questions("- " + "🙂" * 590).questions[0]
        for spec in JevClient._score_questions(q, True, any_ask=True).values():
            self.assertLessEqual(
                utf16_units(spec["instructions"]), MAX_INSTRUCTION_UNITS
            )


class EarlierPendingTests(ReconsiderFixture):
    async def test_pending_turn_inside_prior_window_is_reviewed_after_screening(self):
        self.s.lines[2]["screened"] = False
        self.later("Some other comment.")
        self.q.decision_lines = [0, 1, 3]
        self.assertFalse(await app.reconsider_answers())
        self.s.lines[2]["screened"] = True
        self.assertTrue(await app.reconsider_answers())


class PendingStopTests(ReconsiderFixture):
    async def test_stop_reports_pending_screening_as_incomplete(self):
        self.s.lines[2]["screened"] = False
        self.s.lines[2]["reviewed"] = True
        self.s.lines[2]["review_failed"] = True
        self.later("Different topic.")
        self.assertIn("incomplete", await app.final_scores(timeout=1))
        self.assertTrue(self.q.answered)


class FitIndependenceTests(unittest.TestCase):
    def test_scope_guard_does_not_block_next_question_fit(self):
        q = parse_questions("- What is current staffing?").questions[0]
        apply_scores(
            [q], {"1": (0.99, 0.98), "1/scope": (0.1, None)}, {"1": "new"}, thresholds()
        )
        self.assertFalse(q.answered)
        self.assertEqual(q.fit_score, 0.98)
