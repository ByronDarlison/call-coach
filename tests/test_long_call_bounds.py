"""Long-call bounds. Every line of speech here is invented. No network and no sound.

The event stream is driven in process. This does not open a browser, so it cannot measure
layout, paint, scrollHeight, or whether a tab switch moved pixels on screen. It measures the
server events the page would receive, and how soon Stop returns while the last pass is running.
"""

import asyncio
import json
import os
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from starlette.requests import Request

from callcoach import app, store
from callcoach.jev import JevClient, LineCheck, ScoringLimited, thresholds
from callcoach.questions import Question

from .test_core import FakeJev, fresh_session, line


def event_request():
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 123),
        "server": ("127.0.0.1", 9),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def parse_event(chunk):
    text = chunk.decode() if isinstance(chunk, (bytes, bytearray)) else chunk
    name, data = "message", []
    for row in text.splitlines():
        if row.startswith("event: "):
            name = row[7:]
        elif row.startswith("data: "):
            data.append(row[6:])
    return name, json.loads("\n".join(data)) if data else {}


def invented_lines(count=1800, minutes=85):
    span = minutes * 60
    rows = []
    for i in range(count):
        start = i * span / (count - 1)
        who = "You" if i % 2 == 0 else "Them"
        rows.append(
            line(
                i,
                who,
                f"Invented turn {i} about a made up shop.",
                start=start,
                end=start + 1,
            )
        )
    return rows


class QuietClient:
    def __init__(self, answers):
        self.posts = 0
        self.answers = answers
        self.status = 200

    async def post(self, *args, **kwargs):
        self.posts += 1
        status, answers = self.status, self.answers

        class Response:
            status_code = status
            headers: ClassVar[dict[str, str]] = {"retry-after": "0"}

            def json(self):
                return {
                    "answers": answers,
                    "usage": {"input_tokens": 3, "output_tokens": 1},
                }

            def raise_for_status(self):
                return None

        return Response()

    async def aclose(self):
        return None


def jev_client(limits):
    os.environ["CC_TEST_KEY"] = "invented"
    client = JevClient(
        {"api_key_env": "CC_TEST_KEY", "url": "https://jev.invalid/v1"}, limits
    )
    return client


QUESTION = {"contradiction": {"type": "noul", "instructions": "Invented check."}}
ANSWER = {"contradiction": {"noul": 0.2}}


async def ask(client, purpose="contradiction"):
    return await client._ask(purpose, "Invented state about a made up shop.", QUESTION)


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        task = app.stop_task
        app.stop_task = None
        app.jev = None
        app.pipeline = None
        app.FINAL_SECONDS = 240
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_long_call_events_stay_inside_five_seconds_and_stop_returns(self):
        s = fresh_session()
        s.started = datetime(2026, 6, 1, 9, 0, 0)
        s.state = "listening"
        s.lines = invented_lines()
        self.assertGreaterEqual(s.lines[-1]["start"] - s.lines[0]["start"], 85 * 60 - 1)
        self.assertEqual(len(s.lines), 1800)
        original = s.snapshot
        calls = {"n": 0}

        def counting(*args, **kwargs):
            calls["n"] += 1
            return original(*args, **kwargs)

        s.snapshot = counting
        response = await app.events(event_request())
        iterator = response.body_iterator
        try:
            opened = time.monotonic()
            name, first = parse_event(await iterator.__anext__())
            self.assertLess(time.monotonic() - opened, 5)
            self.assertEqual(name, "message")
            self.assertEqual(len(first["lines"]), 1800)
            self.assertEqual(calls["n"], 1)
            version = s.version
            s.partial["You"] = "Invented partial about the made up shop."
            await s.bump(partial=True)
            self.assertEqual(s.version, version)
            name, partial = parse_event(await asyncio.wait_for(iterator.__anext__(), 5))
            self.assertEqual(name, "partial")
            self.assertEqual(partial["partial"]["You"], s.partial["You"])
            self.assertNotIn("questions", partial)
            self.assertEqual(calls["n"], 1)
            gaps = []
            last = time.monotonic()
            seen = set()

            async def produce():
                for i in range(8):
                    s.partial["Them"] = f"Invented partial {i}"
                    await s.bump(partial=True)
                    await asyncio.sleep(0.2)
                await asyncio.sleep(2.4)

            producer = asyncio.create_task(produce())
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and "heartbeat" not in seen:
                kind, _payload = parse_event(
                    await asyncio.wait_for(iterator.__anext__(), 5)
                )
                now = time.monotonic()
                gaps.append(now - last)
                last = now
                seen.add(kind)
            await producer
            self.assertIn("partial", seen)
            self.assertIn("heartbeat", seen)
            self.assertTrue(gaps)
            self.assertLessEqual(max(gaps), 5)
        finally:
            await iterator.aclose()

        holder = {"go": asyncio.Event()}

        class Waiting(FakeJev):
            async def score(self, lines, items, **kwargs):
                await holder["go"].wait()
                return {item.key: (0.2, None) for item in items}

            async def aclose(self):
                return None

        folder = Path(os.environ["CALL_COACH_HOME"]) / "bounds-stream"
        folder.mkdir(exist_ok=True)
        s.questions_path = folder / "questions.md"
        s.questions_path.write_text(
            "# Invented\n\n- When did the invented shop open?\n", encoding="utf-8"
        )
        app.jev = Waiting()
        app.FINAL_SECONDS = 30
        started = time.monotonic()
        response = await app.api_stop(None)
        elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 200)
        self.assertLess(elapsed, 2)
        self.assertEqual(s.state, "stopping")
        self.assertEqual(s.stop_pass, "running")
        holder["go"].set()
        await asyncio.wait_for(app.stop_task, 5)
        self.assertEqual(s.stop_pass, "completed")
        self.assertIn("Stop pass completed.", s.status)

    async def test_a_due_heartbeat_is_not_held_behind_a_slow_snapshot(self):
        s = fresh_session()
        s.state = "listening"
        s.lines = [line(0, "You", "Invented question about a made up shop.")]
        response = await app.events(event_request())
        iterator = response.body_iterator
        original = s.snapshot
        slow_calls = {"n": 0}

        async def slow(*args, **kwargs):
            slow_calls["n"] += 1
            await asyncio.sleep(3)
            return original(*args, **kwargs)

        try:
            await iterator.__anext__()
            s.snapshot = slow
            s.touch(s.lines[0])
            await s.bump()
            started = time.monotonic()
            name, payload = parse_event(await asyncio.wait_for(iterator.__anext__(), 3))
            elapsed = time.monotonic() - started
            self.assertEqual(name, "heartbeat")
            self.assertLess(elapsed, 2.5)
            self.assertEqual(payload["state"], s.state)
            self.assertGreaterEqual(slow_calls["n"], 1)
        finally:
            await iterator.aclose()


class CeilingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clients = []

    async def asyncTearDown(self):
        app.jev = None
        for client in self.clients:
            await client.aclose()

    def open_client(self, limits):
        client = jev_client(dict(limits))
        real = client.client
        client.client = QuietClient(ANSWER)
        self.clients.append(real)
        self.clients.append(client)
        return client

    async def test_default_ceiling_is_3000_and_the_next_attempt_is_refused(self):
        self.assertEqual(thresholds()["attempt_ceiling"], 3000)
        self.assertEqual(thresholds()["contradiction_ceiling"], 200)
        client = self.open_client(thresholds())
        for _ in range(3000):
            await ask(client, "answer")
        self.assertEqual(client.client.posts, 3000)
        with self.assertRaises(ScoringLimited) as caught:
            await ask(client, "answer")
        self.assertEqual(caught.exception.kind, "attempt")
        self.assertEqual(client.client.posts, 3000)
        self.assertEqual(client.health.state, "ok")
        self.assertIn("scoring has stopped", str(caught.exception))
        self.assertIn("3000 attempt limit", str(caught.exception))

    async def test_a_lowered_ceiling_and_a_retry_both_count(self):
        limits = thresholds()
        limits["attempt_ceiling"] = 2
        client = self.open_client(limits)
        await ask(client, "answer")
        await ask(client, "answer")
        with self.assertRaises(ScoringLimited):
            await ask(client, "answer")
        self.assertEqual(client.client.posts, 2)
        retry = self.open_client(thresholds())
        retry.limits["attempt_ceiling"] = 1
        retry.client.status = 500
        with self.assertRaises(ScoringLimited):
            await ask(retry, "answer")
        self.assertEqual(retry.client.posts, 1)
        self.assertEqual(retry.stats.attempts, 1)
        self.assertEqual(retry.health.state, "ok")

    async def test_the_201st_contradiction_is_not_sent_and_a_hand_tick_still_works(
        self,
    ):
        s = fresh_session()
        s.state = "listening"
        s.lines = [
            line(0, "You", "When did the invented shop open?"),
            line(1, "Them", "It opened in an invented March."),
            line(2, "Them", "The opening was an invented April."),
        ]
        q = s.questions[0]
        q.decide("answered", "jev", 0.9)
        q.decision_lines = [1]
        client = self.open_client(thresholds())
        app.jev = client
        for _ in range(200):
            await ask(client)
        self.assertEqual(client.client.posts, 200)
        await app.score_pass(now=100)
        self.assertEqual(client.stats.purpose_attempts.get("contradiction"), 200)
        self.assertGreaterEqual(client.client.posts, 200)
        self.assertEqual(s.state, "listening")
        self.assertIsNone(s.scoring_limit)
        self.assertIn("rechecks have stopped", s.recheck_limit)
        self.assertIn("Scoring continues.", s.recheck_limit)
        self.assertNotIn("scoring has stopped", s.recheck_limit)
        self.assertNotIn("answer_review_failed", app.cache)
        snap = s.snapshot(with_review=False)
        self.assertIsNone(snap["scoring_limit"])
        self.assertIn("Scoring continues.", snap["recheck_limit"])
        app.set_state(s.questions[1].key, "answered", "you")
        self.assertTrue(s.questions[1].answered)
        self.assertEqual(s.state, "listening")
        after = client.client.posts
        with self.assertRaises(ScoringLimited):
            await ask(client)
        self.assertEqual(client.client.posts, after)
        self.assertEqual(client.stats.purpose_attempts.get("contradiction"), 200)

    async def test_a_recheck_limit_still_matches_and_ticks_a_later_question(self):
        s = fresh_session()
        s.state = "listening"
        s.lines = [
            line(0, "You", "When did the invented shop open?"),
            line(1, "Them", "It opened in an invented March."),
            line(2, "Them", "The opening was an invented April."),
        ]
        q = s.questions[0]
        q.decide("answered", "jev", 0.9)
        q.decision_lines = [1]
        limits = thresholds()
        limits["contradiction_ceiling"] = 1
        client = self.open_client(limits)

        async def match_later(text, context, group, parents, terms=None):
            return LineCheck(
                is_question=0.99,
                match="3",
                match_score=0.99,
                match_margin=0.9,
                substantive=0.99,
                injection=0.0,
            )

        async def keep_scoring(lines, items, **kwargs):
            return {item.key: (0.99, None) for item in items} | {
                f"{item.key}/scope": (0.99, None) for item in items
            }

        client.check_interviewer_turn = match_later
        client.score = keep_scoring
        app.jev = client
        await app.score_pass(now=10)
        self.assertEqual(client.stats.purpose_attempts.get("contradiction"), 1)
        self.assertEqual(client.client.posts, 1)
        await app.score_pass(now=20)
        self.assertEqual(client.stats.purpose_attempts.get("contradiction"), 1)
        self.assertEqual(client.client.posts, 1)
        self.assertIsNone(s.scoring_limit)
        self.assertIn("Scoring continues.", s.recheck_limit)
        self.assertNotIn("scoring has stopped", s.recheck_limit)
        later = line(
            3,
            "You",
            "How many invented emails went out from the made up shop?",
            screened=False,
        )
        s.lines.append(later)
        await app.review_line(later)
        self.assertEqual(later.get("asked"), "3")
        self.assertTrue(s.find("3").asked)
        s.lines.append(line(4, "Them", "About forty invented emails went out."))
        await app.score_pass(now=30)
        self.assertEqual(client.stats.purpose_attempts.get("contradiction"), 1)
        self.assertEqual(client.client.posts, 1)
        self.assertTrue(s.find("3").answered)
        self.assertEqual(s.find("3").decided_by, "jev")
        snap = s.snapshot(with_review=False)
        self.assertIn("Scoring continues.", snap["recheck_limit"])
        self.assertNotIn("scoring has stopped", snap["recheck_limit"])
        self.assertIsNone(snap["scoring_limit"])


class StopStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        task = app.stop_task
        app.stop_task = None
        app.jev = None
        app.FINAL_SECONDS = 240
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def prepare(self, jev):
        s = fresh_session()
        folder = Path(os.environ["CALL_COACH_HOME"]) / "bounds-stop"
        folder.mkdir(exist_ok=True)
        s.questions_path = folder / "questions.md"
        s.questions_path.write_text(
            "# Invented\n\n- When did the invented shop open?\n", encoding="utf-8"
        )
        s.started = datetime(2026, 6, 1, 9, 0, 0)
        s.state = "listening"
        s.lines = [
            line(0, "You", "When did the invented shop open?"),
            line(1, "Them", "It opened in an invented March."),
            line(2, "Them", "Actually it was an invented April."),
        ]
        q = s.questions[0]
        q.decide("answered", "jev", 0.9)
        q.decision_lines = [1]
        app.jev = jev
        app.stop_task = None
        return s

    async def test_stop_returns_while_the_pass_runs_and_can_time_out(self):
        class Slow(FakeJev):
            async def score(self, lines, items, **kwargs):
                await asyncio.sleep(30)
                return {item.key: (0.2, None) for item in items}

            async def aclose(self):
                return None

        s = self.prepare(Slow())
        app.FINAL_SECONDS = 0.3
        started = time.monotonic()
        await app.request_stop()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(s.state, "stopping")
        self.assertEqual(s.stop_pass, "running")
        await asyncio.wait_for(app.stop_task, 3)
        self.assertEqual(s.stop_pass, "timed out")
        self.assertIn("timed out", s.status)

    async def test_stop_pass_can_fail(self):
        class Broken(FakeJev):
            async def contradiction(self, item, accepted, later):
                raise RuntimeError("invented stop failure")

            async def aclose(self):
                return None

        s = self.prepare(Broken())
        await app.stop_session()
        self.assertEqual(s.state, "saved")
        self.assertEqual(s.stop_pass, "failed")
        self.assertIn("Stop pass failed.", s.status)

    async def test_stop_pass_can_reach_the_limit(self):
        class Limited(FakeJev):
            async def contradiction(self, item, accepted, later):
                raise ScoringLimited("attempt", 1500)

            async def aclose(self):
                return None

        s = self.prepare(Limited())
        await app.request_stop()
        await asyncio.wait_for(app.stop_task, 5)
        self.assertEqual(s.stop_pass, "limit reached")
        self.assertIn("scoring has stopped", s.scoring_limit)
        self.assertIn("Stop pass limit reached.", s.status)
        saved = json.loads((store.call_dir(s.call_id) / "results.json").read_text())
        self.assertTrue(
            any("scoring has stopped" in note for note in saved["problems"])
        )


class TidyTests(unittest.IsolatedAsyncioTestCase):
    def test_math_is_imported_once(self):
        text = Path("callcoach/app.py").read_text(encoding="utf-8")
        self.assertEqual(text.count("\nimport math\n"), 1)

    def test_saved_support_ids_that_cannot_be_resolved_are_dropped(self):
        s = fresh_session()
        q = s.questions[0]
        q.decision_support = [7, "nope", True]
        saved = s.record()
        self.assertEqual(saved["questions"][0]["decision_support"], [])
        self.assertEqual(q.decision_support, [7, "nope", True])
        loaded = app.item_from_record(
            {
                "text": "When did the invented shop open?",
                "number": 1,
                "decision_support": [4, "nope", True, 4.5, {"id": 4}],
                "scoring_events": [{"id": 4, "key": "1"}, {"id": "nope", "key": "1"}],
            },
            Question,
        )
        self.assertEqual(loaded.decision_support, [4])
        again = app.item_from_record(
            {
                "text": "When did the invented shop open?",
                "number": 1,
                "decision_support": [4, "nope"],
            },
            Question,
        )
        self.assertEqual(again.decision_support, [])

    def test_event_by_id_rejects_duplicates_non_events_and_a_mismatched_index(self):
        s = fresh_session()
        s.lines = [line(12, "Them", "Invented answer about a made up shop.")]
        q = s.questions[0]
        q.windows = [[0, 20]]
        entry = app.append_scoring_event(
            q, "live", 0, app.revision([s.lines[0]]), [12], 0.8, 0.9, None
        )
        real = app.event_by_id(entry)
        self.assertIs(real, s.scoring_index[entry])
        twin = app.ScoringEvent(
            id=real.id,
            key=real.key,
            phase=real.phase,
            window=real.window,
            raw_start=real.raw_start,
            raw_end=real.raw_end,
            revision=real.revision,
            lines=real.lines,
            score=real.score,
            scope=real.scope,
            part0=real.part0,
        )
        s.scoring_events.append(twin)
        self.assertIsNone(app.event_by_id(entry))
        s.scoring_events.pop()
        s.scoring_index[entry] = {"id": entry}
        self.assertIsNone(app.event_by_id(entry))
        s.scoring_index[entry] = real
        other = app.ScoringEvent(
            id=real.id,
            key=real.key,
            phase=real.phase,
            window=real.window,
            raw_start=real.raw_start,
            raw_end=real.raw_end,
            revision=real.revision,
            lines=real.lines,
            score=real.score,
            scope=0.2,
            part0=real.part0,
        )
        s.scoring_index[entry] = other
        self.assertIsNone(app.event_by_id(entry))
        self.assertEqual(s.scoring_events[0].scope, 0.9)

    async def test_checkpoint_dump_and_fsync_leave_the_event_loop(self):
        s = fresh_session()
        s.started = datetime(2026, 6, 1, 9, 0, 0)
        seen = []
        original = store.write_atomic

        def spy(path, text, private=True):
            seen.append(threading.current_thread().name)
            return original(path, text, private=private)

        store.write_atomic = spy
        try:
            await app.checkpoint()
        finally:
            store.write_atomic = original
        self.assertTrue(seen)
        self.assertNotEqual(seen[0], threading.current_thread().name)
        saved = json.loads((store.call_dir(s.call_id) / "state.json").read_text())
        self.assertEqual(saved["call_id"], s.call_id)


if __name__ == "__main__":
    unittest.main()
