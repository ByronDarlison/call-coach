"""Start is ready from the choices already made. Invented questions and client files only."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from callcoach import app, closeout, security, store

CLIENT = """# Example Co

## Outstanding work

| Item | Status | Due | Owner | Source |
|---|---|---|---|---|
| Send the revised notes | active | 2026-12-01 | Pat Lee | Example memo |
| Archive the old draft | done | | Jordan Lee | Example review |

## Notes

Keep this unrelated note.
"""

PLAIN = "# Planning call\n\nClient: example-co\n\n- What should change next quarter?\n"
COMPILED = """# Planning call

Compiled: 2026-12-01

Client: example-co

Open with the goal.

- What should change next quarter?
"""


class StartPageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="call-coach-start-")
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.client_folder, self.support = folder / "clients", folder / "private"
        self.client_folder.mkdir()
        (self.client_folder / "example-co.md").write_text(CLIENT)
        (self.client_folder / "other-co.md").write_text(
            CLIENT.replace("# Example Co", "# Other Co").replace(
                "revised notes", "other notes"
            )
        )
        self.questions = folder / "planning-call.md"
        self.questions.write_text(PLAIN)
        for change in (
            patch.dict(os.environ, {"CALL_COACH_CLIENTS_DIR": str(self.client_folder)}),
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
        self.owner = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=security.Guard(app.mcp.streamable_http_app(), 4800)
            ),
            base_url="http://127.0.0.1:4800",
        )
        self.addAsyncCleanup(self.owner.aclose)
        self.headers = {"X-Call-Coach": "1", "Origin": "http://127.0.0.1:4800"}
        self.owner.cookies.set(security.COOKIE, security.page_cookie(security.token()))
        app.load_questions(self.questions)

    async def post(self, suffix, **data):
        return await self.owner.post("/api/" + suffix, json=data, headers=self.headers)

    async def good(self, suffix, **data):
        response = await self.post(suffix, **data)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json().get("result")

    async def test_choosing_a_client_prepares_the_call_without_another_confirm(self):
        denied = await self.post("start", client="example-co")
        self.assertEqual(denied.status_code, 400)
        self.assertIn("Confirm the client", denied.json()["error"])
        self.assertFalse(app.start_client_ready("example-co"))
        prep = await self.good("actions/client", client="example-co", participant="")
        self.assertEqual(prep["client"], "example-co")
        self.assertEqual(
            [item["text"] for item in prep["prior"]], ["Send the revised notes"]
        )
        ident = prep["prior"][0]["id"]
        self.assertEqual(await self.good("actions/raise", ids=[ident]), [ident])
        updated = await self.good(
            "actions/client", client="example-co", participant="Pat Lee", mark=2
        )
        self.assertEqual(updated["participant"], "Pat Lee")
        self.assertEqual(updated["chosen"], [ident])
        self.assertTrue(app.start_client_ready("example-co"))
        stale = await self.good(
            "actions/client", client="example-co", participant="", mark=1
        )
        self.assertEqual(stale["participant"], "Pat Lee")
        self.assertEqual(stale["chosen"], [ident])
        switched = await self.good(
            "actions/client", client="other-co", participant="Pat Lee"
        )
        self.assertEqual(switched["client"], "other-co")
        self.assertEqual(switched["chosen"], [])
        self.assertEqual(
            [item["text"] for item in switched["prior"]], ["Send the other notes"]
        )
        page = (await self.owner.get("/")).text
        script = (await self.owner.get("/static/actions.js")).text
        self.assertNotIn("Confirm client", page)
        self.assertNotIn("confirm-client", script)
        self.assertIn('"/api/actions/client"', script)
        self.assertIn("prepareClient();", script)
        self.assertIn('$("call-participant").oninput = () => prepareClient();', script)

    async def test_compiled_questions_hide_carry_over_and_still_allow_start(self):
        self.questions.write_text(COMPILED)
        app.load_questions(self.questions)
        self.assertTrue(app.browser_actions()["compiled"])
        self.assertEqual(app.session.client_hint, "example-co")
        question = app.session.questions[0]
        self.assertEqual(question.text, "What should change next quarter?")
        self.assertEqual(question.intro, ["Open with the goal."])
        self.assertNotIn("Compiled:", question.text)
        prep = await self.good("actions/client", client="example-co")
        self.assertEqual(
            [item["text"] for item in prep["prior"]], ["Send the revised notes"]
        )
        self.assertEqual(prep["chosen"], [])
        self.assertTrue(app.start_client_ready("example-co"))
        self.assertFalse(
            closeout.compiled_file(
                "# Planning call\n\n- What should change next quarter?\nCompiled: later\n"
            )
        )
        self.questions.write_text(PLAIN)
        app.load_questions(self.questions)
        self.assertFalse(app.browser_actions()["compiled"])
        page = (await self.owner.get("/")).text
        script = (await self.owner.get("/static/actions.js")).text
        self.assertIn("s.actions.compiled", script)
        self.assertIn("panel.hidden = hide || !context?.client", script)
        disabled = page.split('$("start").disabled', 1)[1].split(";", 1)[0]
        self.assertNotIn("chosen", disabled)

    async def test_disabled_start_names_the_first_missing_requirement(self):
        page = (await self.owner.get("/")).text
        note = page.split("function startNote(s)", 1)[1].split(
            "function renderHeader", 1
        )[0]
        sentences = (
            "Choose questions first",
            "Choose a client or No client",
            "Wait for client details to load",
        )
        positions = [note.index(sentence) for sentence in sentences]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(note.index(sentences[2]), note.index("s.status"))
        self.assertIn('s.state === "save_failed"', note)
        self.assertIn("Use headphones. Call Coach never stops a call by itself.", note)
        self.assertIn('id="start-note"', page)
        self.assertIn('$("start-note").textContent = startNote(s);', page)
