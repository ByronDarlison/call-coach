"""Neutral examples through the review logic and signed-in page routes."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from callcoach import app, security, store
from callcoach.jev import apply_parts, part_key, thresholds
from callcoach.questions import parse_questions, render_results
from callcoach.review import date_reviews, plan_review

from .test_core import fresh_session, line
from .test_regressions import ctx

START = datetime(2026, 11, 28, 10)


class ReviewTests(unittest.TestCase):
    def test_equivalent_and_unrelated_dates_do_not_conflict(self):
        lines = [
            line(0, "You", "Workshop starts December 1."),
            line(1, "Them", "Workshop starts 1 Dec."),
            line(2, "Them", "Payroll closes December 2."),
        ]
        self.assertEqual(date_reviews(lines, START.year), [])
        lines.append(line(3, "Them", "Workshop starts December 2."))
        (flag,) = date_reviews(lines, START.year)
        self.assertEqual(flag["reference_ids"], [1, 3])

    def test_only_related_open_preparation_questions_get_plan_suggestions(self):
        related, other = parse_questions(
            "- Who attends the annual planning session?\n- Who attends payroll training?"
        ).questions
        hypothetical = line(0, "Them", "We could postpone the annual planning session.")
        actual = line(1, "Them", "We canceled the annual planning session.")
        self.assertIsNone(plan_review(related, [hypothetical]))
        self.assertIsNone(plan_review(other, [actual]))
        self.assertEqual(plan_review(related, [actual])["id"], 1)
        self.assertEqual(related.status, "open")
        dated = parse_questions(
            "- Who attends the December 1 planning session?"
        ).questions[0]
        moved = line(2, "You", "Let's cancel the December 1 session.")
        self.assertEqual(plan_review(dated, [moved], 2026)["id"], 2)

    def test_bare_day_flags_only_one_unambiguous_preparation_item(self):
        s = fresh_session()
        s.started = START
        s.questions = parse_questions(
            "- Who is attending the Dec. 10th workshop?\n- Who is attending the Dec. 11 session?"
        ).questions
        s.lines = [
            line(
                0,
                "You",
                "All right, so let’s cancel the 10th, tell the venue. Maybe we can meet later.",
            )
        ]
        first, second = s.snapshot()["questions"]
        self.assertEqual(first["plan_review"]["id"], 0)
        self.assertIsNone(second["plan_review"])
        self.assertEqual(first["status"], "open")
        s.questions = parse_questions(
            "- Who is attending the Dec. 10th workshop?\n- Who is attending the January 10 course?"
        ).questions
        self.assertTrue(
            all(q["plan_review"] is None for q in s.snapshot()["questions"])
        )

    def test_ordinal_plan_keeps_tentative_or_interrogative_language_unflagged(self):
        s = fresh_session()
        s.started = START
        s.questions = parse_questions("- Who attends the Dec. 10 workshop?").questions
        for text in (
            "Should we cancel the 10th?",
            "Let's cancel the 10th?",
            "Let's cancel the 10th, if we can't get a room.",
            "Let's cancel the 10th, maybe.",
        ):
            with self.subTest(text=text):
                s.lines = [line(0, "You", text)]
                self.assertIsNone(s.snapshot()["questions"][0]["plan_review"])
        s.lines = [
            line(0, "You", "Let's cancel the Dec. 10 workshop. Could we meet later?")
        ]
        self.assertEqual(s.snapshot()["questions"][0]["plan_review"]["id"], 0)

    def test_saved_tick_warns_when_its_excerpt_only_supports_outreach(self):
        s = fresh_session()
        (q,) = s.questions = parse_questions(
            "- How many prospects have you talked to?"
        ).questions
        q.decide("answered", "jev")
        q.decision_lines = [0, 1]
        s.lines = [
            line(0, "You", "How many did you contact?"),
            line(1, "Them", "I contacted twenty."),
            line(2, "You", "How many did you speak with?"),
            line(3, "Them", "I would say two."),
        ]
        older = s.snapshot()["questions"][0]
        self.assertTrue(older["answered"])
        self.assertEqual(older["evidence"], [])
        self.assertEqual(
            older["missing"], ["Conversation count in the scoring evidence"]
        )
        self.assertIn(
            "Needs confirmation: Conversation count",
            render_results("Call", START, [q], [], transcript=s.lines),
        )
        q.decision_lines = [0, 1, 2, 3]
        corrected = s.snapshot()["questions"][0]
        self.assertEqual([t["id"] for t in corrected["evidence"]], [3])
        self.assertEqual(corrected["missing"], [])

    def test_live_and_saved_evidence_disappears_after_reopening(self):
        s = fresh_session()
        q = s.questions[0]
        s.lines = [line(0, "You", q.text), line(1, "Them", "We started in June.")]
        q.decide("answered", "jev")
        q.decision_lines = [0, 1]
        view = s.snapshot()["questions"][0]
        self.assertEqual([t["id"] for t in view["evidence"]], [1])
        self.assertIn(
            "Scoring evidence (09:00:00): We started in June.",
            render_results("Call", START, [q], [], transcript=s.lines),
        )
        app.invalidate(s.lines[1])
        self.assertEqual(s.snapshot()["questions"][0]["evidence"], [])
        q.decide("answered", "you")
        self.assertEqual(s.snapshot()["questions"][0]["evidence"], [])
        self.assertIn(
            "ticked by you", render_results("Call", START, [q], [], transcript=s.lines)
        )

    def test_known_unmet_part_is_visible_in_live_and_saved_results(self):
        s = fresh_session()
        q = s.questions[1]
        q.asked, q.part_best, q.part_hits = True, [0.9, 0.1], [1, 0]
        q.parts_answered = 1
        self.assertEqual(s.snapshot()["questions"][1]["missing"], [q.parts[1]])
        self.assertIn(
            "Needs confirmation: " + q.parts[1], render_results("Call", START, [q], [])
        )

    def test_multipart_review_uses_the_actual_scoring_threshold(self):
        s = fresh_session()
        q = s.questions[1]
        q.asked = True
        limits = thresholds({})
        limits.update(answered=0.7, passes=2, strong_margin=0.1)
        apply_parts(
            q,
            {part_key(q.key, 0): (0.99, None), part_key(q.key, 1): (0.72, None)},
            "first pass",
            limits,
        )
        self.assertEqual(q.part_hits, [1, 1])
        self.assertEqual(s.snapshot()["questions"][1]["missing"], [q.parts[1]])


class ReviewRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        storage = patch.multiple(
            store, CALLS=root / "calls", CALLS_INDEX=root / "calls.json"
        )
        storage.start()
        self.addCleanup(storage.stop)
        auth = patch.object(
            security, "TOKEN_FILES", {kind: root / kind for kind in ("owner", "coach")}
        )
        auth.start()
        self.addCleanup(auth.stop)
        self.s = fresh_session()
        self.s.title, self.s.started = "Neutral review call", START
        self.s.questions_path = root / "questions.md"
        self.s.questions = parse_questions(
            "- Who attends the annual planning session?\n- What is the deadline?\n- Who prepares the annual planning agenda?"
        ).questions
        self.s.lines = [
            line(
                0,
                "Them",
                "The deadline is Wednesday, December 1. Another note says December 1.",
            ),
            line(1, "You", "Let's cancel the annual planning session."),
        ]
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=security.Guard(app.mcp.streamable_http_app(), 4800)
            ),
            base_url="http://127.0.0.1:4800",
        )
        self.addAsyncCleanup(self.client.aclose)
        self.client.cookies.set(security.COOKIE, security.page_cookie(security.token()))
        self.client.headers["X-Call-Coach"] = "1"

    async def post(self, route, **body):
        return await self.client.post(
            "/api/review/" + route, json={"call_id": self.s.call_id, **body}
        )

    async def test_date_correction_is_occurrence_bound_and_survives_reopen(self):
        q = self.s.questions[1]
        q.decide("answered", "jev")
        q.decision_lines = [0]
        self.s.questions[2].decide("answered", "you")
        original = self.s.lines[0]["text"]
        (flag,) = self.s.snapshot()["date_reviews"]
        args = {
            "line": 0,
            "text": original,
            "start": flag["start"],
            "heard": flag["heard"],
        }
        self.assertEqual(
            (
                await self.post(
                    "date", **{**args, "start": 1}, replacement="Tuesday, December 1"
                )
            ).status_code,
            400,
        )
        self.assertEqual(self.s.lines[0]["text"], original)
        with patch.object(app, "schedule_review"):
            response = await self.post(
                "date", **args, replacement="Tuesday, December 1"
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.s.lines[0]["raw"], original)
        self.assertIn("Another note says December 1.", self.s.lines[0]["text"])
        self.assertEqual(q.status, "open")
        self.assertTrue(self.s.questions[2].answered)
        await app.save_call()
        self.assertEqual((await self.post("open")).status_code, 200)
        (edit,) = app.session.lines[0]["date_reviews"]
        self.assertEqual(
            (edit["original"], edit["source"], edit["reference_ids"]),
            ("Wednesday, December 1", "owner", [0]),
        )
        self.assertEqual(app.session.snapshot()["date_reviews"], [])
        self.assertIn("Date corrected by owner", Path(app.session.saved[0]).read_text())

    async def test_plan_choices_persist_and_defer_exits_active_queue(self):
        for key, action in (("1", "keep"), ("3", "defer")):
            turn = self.s.snapshot()["questions"][int(key) - 1]["plan_review"]
            response = await self.post(
                "plan", key=key, action=action, line=turn["id"], text=turn["text"]
            )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.s.questions[0].status, "open")
        self.assertIsNone(self.s.snapshot()["questions"][0]["plan_review"])
        self.assertEqual(self.s.questions[2].status, "deferred")
        self.assertNotIn(self.s.questions[2], app.open_items())
        await app.save_call()
        self.assertEqual((await self.post("open")).status_code, 200)
        self.assertEqual(app.session.questions[2].plan_review["action"], "defer")
        self.assertIn("*(deferred)*", Path(app.session.saved[1]).read_text())
        app.set_state("3", "auto", "you")
        self.assertTrue(app.session.eligible(app.session.questions[2]))

    async def test_skip_is_manual_and_confirming_date_changes_no_words(self):
        (flag,) = self.s.snapshot()["date_reviews"]
        original = self.s.lines[0]["text"]
        response = await self.post(
            "date",
            line=0,
            text=original,
            start=flag["start"],
            heard=flag["heard"],
            replacement=None,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.s.lines[0]["text"], original)
        self.assertEqual(self.s.snapshot()["date_reviews"], [])
        response = await self.post(
            "plan", key="1", action="skip", line=1, text=self.s.lines[1]["text"]
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            (self.s.questions[0].status, self.s.questions[0].manual), ("skipped", True)
        )

    async def test_new_routes_require_signed_in_same_origin_page(self):
        response = await self.client.post(
            "/api/review/open", headers={"Origin": "https://example.net"}
        )
        self.assertEqual(response.status_code, 403)
        self.client.cookies.clear()
        response = await self.client.get("/api/review/history")
        self.assertEqual(response.status_code, 401)

    async def test_opening_history_does_not_give_coach_tokens_access(self):
        await app.save_call()
        self.assertEqual((await self.post("open")).status_code, 200)
        for read in (
            app.get_session,
            app.get_transcript,
            app.get_open_questions,
            app.wait_for_update,
        ):
            with self.assertRaisesRegex(RuntimeError, "owner's token"):
                await read(ctx=ctx("coach"))
        self.assertIn(
            self.s.lines[0]["text"], await app.get_transcript(ctx=ctx("owner"))
        )

    async def test_stale_checklist_action_cannot_change_the_current_call(self):
        response = await self.client.post(
            "/api/set",
            json={"call_id": "earlier-call", "key": "1", "state": "answered"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.s.questions[0].status, "open")

    async def test_ordinal_suggestion_can_be_deferred_after_reopening_a_saved_call(
        self,
    ):
        self.s.questions = parse_questions(
            "- Who attends the Dec. 10 workshop?"
        ).questions
        self.s.lines = [
            line(0, "You", "All right, so let's cancel the 10th, tell the venue.")
        ]
        await app.save_call()
        self.assertEqual((await self.post("open")).status_code, 200)
        suggestion = app.session.snapshot()["questions"][0]["plan_review"]
        response = await self.post(
            "plan",
            key="1",
            action="defer",
            line=suggestion["id"],
            text=suggestion["text"],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(app.session.questions[0].status, "deferred")
