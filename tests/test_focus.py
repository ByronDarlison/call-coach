"""Pinned reminders: the private patterns file, a questions-file override, and the owner page."""

import asyncio
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from starlette.requests import Request

from callcoach import app, closeout, focus, security, store
from callcoach.jev import JevClient
from callcoach.questions import parse_questions

from .test_core import FakeJev

ROOT = Path(__file__).resolve().parent.parent
SENTINEL = "Fable-sentinel-9f3c"
LONG = "L" * 161


def ctx(scope: str):
    request = SimpleNamespace(state=SimpleNamespace(cc_scope=scope))
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


class RecordingJev(FakeJev):
    """Records the text a fake Jev would be asked, and never calls a network."""

    def __init__(self):
        super().__init__()
        self.bodies = []

    def _note(self, payload) -> None:
        self.bodies.append(
            payload if isinstance(payload, str) else json.dumps(payload, default=str)
        )

    async def check_interviewer_turn(self, text, *args, **kwargs):
        self._note(
            {
                "check": "interviewer",
                "text": text,
                "args": args,
                "terms": kwargs.get("terms"),
            }
        )
        return await super().check_interviewer_turn(text, *args, **kwargs)

    async def check_answer_turn(self, *args, **kwargs):
        self._note({"check": "answer", "args": args, "terms": kwargs.get("terms")})
        return await super().check_answer_turn(*args, **kwargs)

    async def score(self, lines, items, *args, **kwargs):
        self._note(
            {
                "check": "score",
                "lines": [line.get("text") for line in lines],
                "items": [item.text for item in items],
                "terms": kwargs.get("terms"),
            }
        )
        return {}

    async def aclose(self):
        return None


class FocusTests(unittest.IsolatedAsyncioTestCase):
    """Each test points CALL_COACH_CLIENTS_DIR at its own temporary folder."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="call-coach-focus-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.clients = root / "synthetic-clients-dir"
        self.clients.mkdir()
        self.support = root / "private"
        self.questions = root / "example-call.md"
        self.questions.write_text("# Example call\n\n1. What will you do next?\n")
        self.logs = io.StringIO()
        self.errors = io.StringIO()
        for change in (
            patch.dict(os.environ, {"CALL_COACH_CLIENTS_DIR": str(self.clients)}),
            patch.multiple(
                store,
                SUPPORT=self.support,
                CALLS=self.support / "calls",
                CALLS_INDEX=self.support / "calls.json",
            ),
            patch.object(
                security,
                "TOKEN_FILES",
                {key: self.support / key for key in ("owner", "coach")},
            ),
            patch.multiple(
                app,
                session=app.Session(),
                pipeline=None,
                jev=None,
                tasks={},
                review_tasks={},
                stop_task=None,
            ),
            patch.dict(app.config, {"dev": True}, clear=True),
        ):
            change.start()
            self.addCleanup(change.stop)
        self._stdout = contextlib.redirect_stdout(self.logs)
        self._stderr = contextlib.redirect_stderr(self.errors)
        self._stdout.__enter__()
        self._stderr.__enter__()
        self.addCleanup(self._stderr.__exit__, None, None, None)
        self.addCleanup(self._stdout.__exit__, None, None, None)
        self.owner = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=security.Guard(app.mcp.streamable_http_app(), 4800)
            ),
            base_url="http://127.0.0.1:4800",
            timeout=10,
        )
        self.addAsyncCleanup(self.owner.aclose)
        self.addAsyncCleanup(self.close_if_listening)
        self.owner.cookies.set(security.COOKIE, security.page_cookie(security.token()))
        self.headers = {"X-Call-Coach": "1", "Origin": "http://127.0.0.1:4800"}

    async def close_if_listening(self):
        app.jev = None
        if app.session.running or app.session.state == "save_failed":
            await app.stop_session()
        for task in list(app.tasks.values()) + list(app.review_tasks.values()):
            task.cancel()
        app.tasks.clear()
        app.pipeline = None

    def write_patterns(self, items, heading="## Focus for the next call"):
        internal = self.clients / "internal"
        internal.mkdir(exist_ok=True)
        lines = [heading, ""] + [f"- {item}" for item in items] + [""]
        (internal / "coaching-patterns.md").write_text(
            "\n".join(lines), encoding="utf-8"
        )

    def write_raw(self, text: str | None = None, data: bytes | None = None):
        internal = self.clients / "internal"
        internal.mkdir(exist_ok=True)
        path = internal / "coaching-patterns.md"
        if data is not None:
            path.write_bytes(data)
        else:
            path.write_text(text or "", encoding="utf-8")
        return path

    async def post(self, suffix, **data):
        response = await self.owner.post(
            "/api/" + suffix, json=data, headers=self.headers
        )
        return response

    async def good(self, suffix, **data):
        response = await self.post(suffix, **data)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json().get("result")

    async def one_event(self) -> dict:
        # The in-process ASGI transport reads a whole body before it returns.
        # /events never ends, so call the route and take the first chunk.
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
            "server": ("127.0.0.1", 4800),
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        response = await app.events(Request(scope, receive))
        self.assertEqual(response.status_code, 200)
        iterator = response.body_iterator
        try:
            chunk = await iterator.__anext__()
        finally:
            await iterator.aclose()
        text = chunk.decode() if isinstance(chunk, (bytes, bytearray)) else chunk
        data = next(line[6:] for line in text.splitlines() if line.startswith("data: "))
        return json.loads(data)

    async def focus_event(self) -> dict:
        snap = await self.one_event()
        self.assertIn("focus", snap)
        return snap["focus"]

    def assert_quiet(self, blob: str, *needles: str):
        self.assertNotIn(str(self.clients), blob)
        self.assertNotIn("coaching-patterns", blob)
        self.assertNotIn(SENTINEL, blob)
        for needle in needles:
            self.assertNotIn(needle, blob)

    async def test_focus_default(self):
        items = ["Pause after each answer", "Ask for a date", "Hand the view back"]
        self.write_raw(
            "# Notes\n\n## Focus for the next call\n1. Pause after each answer\n2. Ask for a date\n  - ignored indent\n+ Hand the view back\n## Later\n- Not in the section\n"
        )
        app.load_questions(self.questions)
        got = await self.focus_event()
        self.assertEqual(got["state"], "ok")
        self.assertEqual(got["items"], items)
        self.assertEqual(got["source"], "patterns")
        self.assertFalse(got["no_client"])

    async def test_focus_limits(self):
        self.write_patterns(["One", "Two", "Three", "Four"])
        app.load_questions(self.questions)
        got = await self.focus_event()
        self.assertEqual(got["state"], "ok")
        self.assertEqual(got["items"], ["One", "Two", "Three"])
        self.write_patterns([LONG, "Short one"])
        app.load_questions(self.questions)
        got = await self.focus_event()
        self.assertEqual(got["state"], "malformed")
        self.assertEqual(got["items"], [])
        self.assert_quiet(app.session.status, LONG, "Short one")

    async def test_focus_states(self):
        app.load_questions(self.questions)
        missing = await self.focus_event()
        self.assertEqual(missing["state"], "missing")
        self.assertEqual(missing["items"], [])
        self.assert_quiet(app.session.status)

        self.write_raw("## Something else\n- Pause after each answer\n")
        app.load_questions(self.questions)
        self.assertEqual((await self.focus_event())["state"], "malformed")
        self.assert_quiet(
            app.session.status, "Pause after each answer", "Something else"
        )

        self.write_raw("## Focus for the next call\n\nJust a sentence.\n")
        app.load_questions(self.questions)
        empty = await self.focus_event()
        self.assertEqual(empty["state"], "empty")
        self.assertEqual(empty["items"], [])
        self.assert_quiet(app.session.status, "Just a sentence")

        path = self.write_raw("## Focus for the next call\n- " + SENTINEL + "\n")
        path.chmod(0)
        try:
            app.load_questions(self.questions)
            self.assertEqual((await self.focus_event())["state"], "denied")
            self.assert_quiet(
                app.session.status + self.logs.getvalue() + self.errors.getvalue()
            )
        finally:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)

        target = self.clients / "elsewhere.md"
        target.write_text(
            "## Focus for the next call\n- " + SENTINEL + "\n", encoding="utf-8"
        )
        path.unlink()
        path.symlink_to(target)
        app.load_questions(self.questions)
        self.assertEqual((await self.focus_event())["state"], "malformed")
        self.assert_quiet(app.session.status)

        path.unlink()
        self.write_raw(
            data=b"## Focus for the next call\n- fine\n"
            + (b"x" * (focus.MAX_FOCUS_BYTES + 1))
        )
        app.load_questions(self.questions)
        self.assertEqual((await self.focus_event())["state"], "malformed")
        self.assert_quiet(app.session.status, "fine")

        internal = self.clients / "internal"
        for child in internal.iterdir():
            child.unlink()
        internal.rmdir()
        elsewhere = self.clients / "elsewhere-dir"
        elsewhere.mkdir()
        (elsewhere / "coaching-patterns.md").write_text(
            "## Focus for the next call\n- " + SENTINEL + "\n", encoding="utf-8"
        )
        internal.symlink_to(elsewhere)
        app.load_questions(self.questions)
        self.assertEqual((await self.focus_event())["state"], "malformed")
        self.assert_quiet(app.session.status)

        internal.unlink()
        self.write_raw(
            data=b"## Focus for the next call\n- " + SENTINEL.encode() + b"\xff\n"
        )
        app.load_questions(self.questions)
        self.assertEqual((await self.focus_event())["state"], "malformed")
        self.assert_quiet(
            app.session.status + self.logs.getvalue() + self.errors.getvalue()
        )

        huge = self.questions.with_name("too-long.md")
        huge.write_text(
            f"Reminder: {SENTINEL} {LONG}\n1. What will you do next?\n",
            encoding="utf-8",
        )
        with self.assertRaises(RuntimeError) as raised:
            app.load_questions(huge)
        self.assert_quiet(str(raised.exception), LONG)
        self.assertIn("160", str(raised.exception))
        self.assertIn("What will you do next?", app.session.questions[0].text)

    async def test_reminder_override(self):
        self.write_patterns([SENTINEL])
        text = "# Example call\nLength: 45 minutes\nReminder: Pause after each answer\nreminder: Ask for a date\nPause after each answer.\n1. What will you do next?\nReminder: This stays an opening line\n2. What date will you set?\n"
        parsed = parse_questions(closeout.question_text("Client: sample\n" + text))
        self.assertEqual(parsed.planned_minutes, 45)
        self.assertEqual(
            parsed.reminders, ["Pause after each answer", "Ask for a date"]
        )
        self.assertEqual(
            [q.text for q in parsed.questions],
            ["What will you do next?", "What date will you set?"],
        )
        self.assertEqual(parsed.questions[0].intro, ["Pause after each answer."])
        self.assertEqual(
            parsed.questions[1].intro, ["Reminder: This stays an opening line"]
        )
        self.assertNotIn(
            "Client: sample", [line for q in parsed.questions for line in q.intro]
        )
        jev_state = json.dumps(
            {
                "questions": [q.text for q in parsed.questions],
                "intros": [q.intro for q in parsed.questions],
                "score": JevClient._score_questions(parsed.questions[0], False),
            }
        )
        self.assertNotIn("Ask for a date", jev_state)
        self.assertNotIn(SENTINEL, jev_state)

        self.questions.write_text(text, encoding="utf-8")
        app.load_questions(self.questions)
        got = await self.focus_event()
        self.assertEqual(got["source"], "questions")
        self.assertEqual(got["items"], ["Pause after each answer", "Ask for a date"])
        self.assertNotIn(SENTINEL, json.dumps(got))

        four = (
            "\n".join(f"Reminder: Item {i}" for i in range(1, 5))
            + "\n1. What will you do next?\n"
        )
        with self.assertRaises(ValueError) as raised:
            parse_questions(four)
        self.assertNotIn("Item", str(raised.exception))
        self.assertIn("3", str(raised.exception))
        with self.assertRaises(ValueError) as empty:
            parse_questions("Reminder:\n1. What will you do next?\n")
        self.assertIn("empty", str(empty.exception).casefold())
        self.assertNotIn("What will you do next?", str(empty.exception))

    def test_old_files_unchanged(self):
        example = parse_questions(
            (ROOT / "examples" / "questions.md").read_text(encoding="utf-8")
        )
        self.assertEqual(
            [q.text for q in example.questions],
            [
                "When did you start charging customers?",
                "Who was your first paying customer, and how did you find them?",
                "How many cold emails went out last month?",
                "Out of every 100 cold emails, how many get a reply?",
            ],
        )
        self.assertEqual(
            [q.section for q in example.questions],
            ["Early days", "Early days", "Sales", "Sales"],
        )
        self.assertEqual(example.reminders, [])
        self.assertTrue(all(q.intro == [] for q in example.questions))
        self.assertIsNone(example.planned_minutes)
        self.assertEqual(example.terms, [])
        principles = parse_questions(
            "# Monthly coaching\n\nPause after each answer.\n\n1. What will you do next?\n"
        )
        self.assertEqual(principles.questions[0].intro, ["Pause after each answer."])
        self.assertEqual(principles.questions[0].text, "What will you do next?")
        self.assertEqual(principles.reminders, [])

    async def test_focus_frozen(self):
        self.write_patterns(["Pause after each answer", "Ask for a date"])
        app.load_questions(self.questions)
        await self.good("actions/client", client="")
        await self.good("dev-start", jev=False)
        before = await self.focus_event()
        self.write_patterns(["Changed after the start"])
        self.questions.write_text(
            "Reminder: Changed in the questions file\n1. What will you do next?\n",
            encoding="utf-8",
        )
        app.session.replay_clock = 30
        await self.good("dev-line", speaker="You", text="What will you do next?")
        during = await self.focus_event()
        self.assertEqual(during["items"], before["items"])
        self.assertEqual(during["source"], "patterns")
        await app.stop_session()
        after = await self.focus_event()
        self.assertEqual(after["items"], ["Pause after each answer", "Ask for a date"])
        self.assertNotIn("Changed", json.dumps(after))

    async def test_no_client(self):
        self.write_patterns(["Pause after each answer", "Ask for a date"])
        self.questions.write_text(
            "Reminder: Listen for the real decision\n1. What will you do next?\n",
            encoding="utf-8",
        )
        app.load_questions(self.questions)
        await self.good("actions/client", client="")
        preview = await self.focus_event()
        self.assertEqual(preview["source"], "questions")
        self.assertTrue(preview["no_client"])
        self.assertEqual(preview["items"], ["Listen for the real decision"])
        await self.good("dev-start", jev=False)
        live = await self.focus_event()
        self.assertEqual(live["items"], ["Listen for the real decision"])
        self.assertEqual(live["source"], "questions")
        self.assertTrue(live["no_client"])
        await app.stop_session()

        self.questions.write_text(
            "# Example call\n\n1. What will you do next?\n", encoding="utf-8"
        )
        app.load_questions(self.questions)
        await self.good("actions/client", client="")
        await self.good("dev-start", jev=False)
        default = await self.focus_event()
        self.assertEqual(default["source"], "patterns")
        self.assertTrue(default["no_client"])
        self.assertEqual(
            default["items"], ["Pause after each answer", "Ask for a date"]
        )

    async def test_focus_private(self):
        self.write_patterns([SENTINEL])
        huge = self.questions.with_name("rejected.md")
        huge.write_text(
            f"Reminder: {SENTINEL} {LONG}\n1. What will you do next?\n",
            encoding="utf-8",
        )
        with self.assertRaises(RuntimeError) as raised:
            app.load_questions(huge)
        self.assert_quiet(str(raised.exception), LONG)

        self.questions.write_text(
            f"Reminder: {SENTINEL}\n1. What will you do next?\n", encoding="utf-8"
        )
        returned = await app.load_questions_file(
            path=str(self.questions), ctx=ctx("owner")
        )
        self.assertEqual((await self.focus_event())["items"], [SENTINEL])
        self.assertNotIn(SENTINEL, returned)
        await self.good("actions/client", client="")
        await self.good("dev-start", jev=False)
        app.session.replay_clock = 100
        await self.good(
            "dev-line", speaker="Them", text="We will send the notes tomorrow."
        )
        if app.review_tasks:
            await asyncio.gather(*list(app.review_tasks.values()))
        app.jev = RecordingJev()
        await app.review_line(app.session.lines[-1])
        await app.fetch(
            "privacy", app.session.lines, app.session.items(), False, "answers"
        )
        bodies = "\n".join(app.jev.bodies)
        app.jev = None
        owner = await app.get_session(ctx=ctx("owner"))
        coach = await app.get_session(ctx=ctx("coach"))
        opened = await app.get_open_questions(ctx=ctx("coach"))
        self.assertNotIn("focus", owner)
        self.assertNotIn("focus", coach)
        self.assertIsNone(app.session.snapshot().get("focus"))
        self.assertNotIn("focus", app.session.record())
        blob = "\n".join(
            [
                json.dumps(owner),
                json.dumps(coach),
                json.dumps(opened),
                json.dumps(app.session.record()),
                json.dumps(app.session.snapshot()),
                bodies,
                returned,
                app.session.status,
                self.logs.getvalue(),
                self.errors.getvalue(),
            ]
        )
        self.assert_quiet(blob)
        await app.stop_session()
        saved = await app.read_saved_call(app.session.call_id, ctx=ctx("owner"))
        files = [json.dumps(saved)]
        folder = store.call_dir(app.session.call_id)
        for path in folder.rglob("*"):
            if path.is_file():
                files.append(path.read_text(encoding="utf-8", errors="replace"))
        for path in app.session.saved:
            files.append(Path(path).read_text(encoding="utf-8", errors="replace"))
        index = store.CALLS_INDEX
        if index.exists():
            files.append(index.read_text(encoding="utf-8", errors="replace"))
        self.assert_quiet("\n".join(files))

    async def test_focus_literal(self):
        literal = "<img src=x onerror=alert(1)>"
        self.write_raw(
            "## Focus for the next call\n- " + literal + "\n- **x**\n- bell\x07here\n"
        )
        app.load_questions(self.questions)
        got = await self.focus_event()
        self.assertEqual(got["items"], [literal, "**x**", "bellhere"])
        page = (ROOT / "callcoach" / "static" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("innerHTML", page)
        self.assertNotIn("insertAdjacentHTML", page)
        self.assertNotIn("outerHTML", page)
        self.assertIn('id="focus-strip"', page)
        self.assertIn('id="focus-box"', page)
        self.assertIn("textContent", page)

    async def test_focus_not_from_speech(self):
        self.write_patterns(["Pause after each answer"])
        app.load_questions(self.questions)
        await self.good("actions/client", client="")
        await self.good("dev-start", jev=False)
        before = await self.focus_event()
        app.session.replay_clock = 100
        await self.good("dev-line", speaker="Them", text="Reminder: Heard on the call")
        await self.good(
            "dev-line", speaker="You", text="Reminder: Said by the interviewer"
        )
        if app.review_tasks:
            await asyncio.gather(*list(app.review_tasks.values()))
        line = app.session.lines[0]
        line["worth_follow_up"] = True
        line["screened"] = True
        added = await app.add_question(
            "Reminder: Added by the coach",
            call_id=app.session.call_id,
            from_line=line["id"],
            ctx=ctx("coach"),
        )
        self.assertIn("Added by the coach", added)
        after = await self.focus_event()
        self.assertEqual(after, before)
        self.assertEqual(after["items"], ["Pause after each answer"])
        self.assertNotIn("Reminder:", json.dumps(after))
