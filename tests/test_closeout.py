"""Use the signed-in owner routes and two calls with synthetic client records."""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx

from callcoach import app, closeout, security, store

CLIENT = """# Sample client

## Outstanding work

| Item | Status | Due | Owner | Source |
|---|---|---|---|---|
| Review baseline budget | active | 2026-11-26 | Byron | Sample email |
| Archive prior draft | done | | Sam | Sample review |

## Notes

Keep this unrelated note.
"""


class OwnerCloseoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="call-coach-closeout-")
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.client_folder, self.support = folder / "clients", folder / "private"
        self.client_folder.mkdir()
        self.client_file = self.client_folder / "sample.md"
        self.client_file.write_text(CLIENT)
        self.other = self.client_folder / "other.md"
        self.other.write_text(
            CLIENT.replace("Sample client", "Other client").replace(
                "baseline budget", "other budget"
            )
        )
        self.questions = folder / "sample-questions.md"
        self.questions.write_text(
            "# Sample call\n\nClient: sample\n\n- What changed?\n- Still to ask?\n"
        )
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
        self.addAsyncCleanup(self.close_if_listening)
        self.owner.cookies.set(security.COOKIE, security.page_cookie(security.token()))
        self.headers = {"X-Call-Coach": "1", "Origin": "http://127.0.0.1:4800"}
        app.load_questions(self.questions)

    async def close_if_listening(self):
        if app.session.running:
            await app.stop_session()

    async def post(self, suffix, **data):
        response = await self.owner.post(
            "/api/" + suffix, json=data, headers=self.headers
        )
        return response

    async def good(self, suffix, **data):
        response = await self.post(suffix, **data)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json().get("result")

    async def start(self, client="sample", participant=""):
        prep = await self.good("actions/client", client=client, participant=participant)
        self.assertEqual(prep["client"], client)
        await self.good("dev-start", jev=False)
        return app.session.call_id

    async def add_line(self, speaker, text):
        await self.good("dev-line", speaker=speaker, text=text)

    async def save_review(self, call_id):
        await self.good("stop")
        if app.stop_task is not None:
            await app.stop_task
        self.assertEqual(app.session.state, "saved")
        return await self.good("actions/review", call_id=call_id)

    async def preview(self, call, actions=()):
        return await self.good(
            "actions/preview",
            call_id=call,
            recap="Discussed the revised forecast.",
            actions=list(actions),
        )

    async def test_full_two_call_flow_updates_same_action_and_uses_confirmed_client(
        self,
    ):
        self.assertEqual(app.session.client_hint, "sample")
        denied = await self.post("start", client="sample")
        self.assertEqual(denied.status_code, 400)
        self.assertIn("Confirm the client", denied.json()["error"])
        call = await self.start()
        await self.add_line("Them", "I'll send the revised forecast by Friday.")
        broken = await self.post("actions/review", call_id=call)
        self.assertEqual(broken.status_code, 400)
        self.assertEqual(self.client_file.read_text(), CLIENT)
        suggestion = app.browser_actions()["current"]["candidates"][0]
        self.assertEqual(suggestion["text"], "Send the revised forecast")
        self.assertTrue(suggestion["due"])
        self.assertEqual((await app.get_session()).get("actions"), None)
        action = await self.good(
            "actions/live",
            call_id=call,
            id=suggestion["id"],
            text=suggestion["text"],
            owner="Sam",
            due=suggestion["due"],
            decision="kept",
        )
        self.assertEqual(action["candidates"][0]["decision"], "kept")
        review = await self.save_review(call)
        self.assertEqual(review["actions"][0]["owner"], "Sam")
        self.assertEqual(review["actions"][0]["source"]["id"], 0)
        self.assertEqual(
            review["actions"][0]["source"]["text"],
            "I'll send the revised forecast by Friday.",
        )
        self.assertEqual(len(app.session.questions), 2)
        self.assertIn("Software", {f["kind"] for f in review["findings"]})
        plan = await self.preview(call, [review["actions"][0]["id"]])
        self.assertEqual(plan["destination"], str(self.client_file.resolve()))
        self.assertIn("Send the revised forecast", plan["diff"])
        self.assertEqual(self.client_file.read_text(), CLIENT)

        await asyncio.gather(
            *(
                self.good("actions/approve", call_id=call, plan=plan["id"])
                for _ in range(2)
            )
        )
        original = self.client_file.read_text()
        self.assertEqual(original.count(closeout.filed_marker(call)), 1)
        self.assertIn("Keep this unrelated note.", original)
        call_two = await self.start()
        self.assertNotEqual(call, call_two)
        recalled = app.browser_actions()["current"]["prior"]
        self.assertEqual({item["owner"] for item in recalled}, {"Byron", "Sam"})
        self.assertNotIn("Archive prior draft", [item["text"] for item in recalled])
        await self.add_line("Them", "I sent the revised forecast.")
        update = app.browser_actions()["current"]["candidates"][0]
        self.assertEqual(update["id"], suggestion["id"])
        self.assertEqual(update["status"], "awaiting_review")
        review_two = await self.save_review(call_two)
        self.assertEqual(review_two["actions"], [])
        await self.good(
            "actions/review-edit",
            call_id=call_two,
            id=update["id"],
            text=update["text"],
            owner="Casey",
            due="2026-12-01",
            status="awaiting_review",
            line=0,
        )
        plan_two = await self.preview(call_two, [update["id"]])
        await self.good("actions/approve", call_id=call_two, plan=plan_two["id"])
        current = closeout.Sheet.read("sample")
        self.assertEqual(current.items[update["id"]]["status"], "awaiting_review")
        self.assertEqual(current.items[update["id"]]["owner"], "Casey")
        self.assertEqual(current.items[update["id"]]["due"], "2026-12-01")
        self.assertEqual(
            self.client_file.read_text().count(f"call-coach-action:{update['id']}"), 1
        )
        self.assertNotIn("revised forecast", self.other.read_text())
        results = await app.read_saved_call(call_two)
        self.assertNotIn("action_context", json.dumps(results))

    async def test_saved_agreements_require_owner_evidence_and_a_fresh_approval(self):
        call = await self.start()
        await self.add_line("You", "If the estimates are right, I'll drop it.")
        await self.add_line("Them", "I'll bring the workshop materials.")
        suggestions = app.browser_actions()["current"]["candidates"]
        self.assertEqual(len(suggestions), 2)
        review = await self.save_review(call)
        self.assertEqual(review["actions"], [])
        self.assertEqual(self.client_file.read_text(), CLIENT)
        denied = await self.post(
            "actions/preview", call_id=call, actions=[suggestions[0]["id"]]
        )
        self.assertEqual(denied.status_code, 400)
        lines = await self.good("actions/review-lines", call_id=call)
        self.assertEqual(lines[1]["text"], "I'll bring the workshop materials.")
        fields = {
            "call_id": call,
            "text": "Bring the workshop materials",
            "owner": "Sam",
            "status": "active",
            "line": 1,
        }
        for change in ({"owner": "Them"}, {"owner": ""}, {"line": True}, {"line": 500}):
            rejected = await self.post("actions/review-edit", **(fields | change))
            self.assertEqual(rejected.status_code, 400)
        draft = await self.good("actions/review-edit", **fields)
        action = draft["actions"][0]
        reopened = await self.good("actions/review", call_id=call)
        self.assertEqual(reopened["actions"], [action])
        plan = await self.preview(call, [action["id"]])
        self.assertIn("transcript line 2", plan["diff"])
        self.assertEqual(self.client_file.read_text(), CLIENT)
        path = store.call_dir(call) / "results.json"
        record = json.loads(path.read_text())
        record["lines"][1]["text"] = "I'll bring the final workshop materials."
        path.write_text(json.dumps(record))
        rejected = await self.post("actions/approve", call_id=call, plan=plan["id"])
        self.assertIn("transcript evidence changed", rejected.json()["error"])
        self.assertEqual(self.client_file.read_text(), CLIENT)
        second_plan = await self.preview(call, [action["id"]])
        await self.good(
            "actions/review-edit",
            **(fields | {"id": action["id"], "text": "Bring final materials"}),
        )
        rejected = await self.post(
            "actions/approve", call_id=call, plan=second_plan["id"]
        )
        self.assertEqual(rejected.status_code, 400)
        third_plan = await self.preview(call, [action["id"]])
        await self.good("actions/approve", call_id=call, plan=third_plan["id"])
        self.assertIn("Bring final materials", self.client_file.read_text())

    async def test_live_action_without_source_can_be_repaired_or_removed_before_filing(
        self,
    ):
        call = await self.start()
        await self.add_line("You", "Tuesday works for the workshop.")
        await self.good(
            "actions/live",
            call_id=call,
            new=True,
            decision="kept",
            text="Run the workshop",
            owner="Byron",
        )
        review = await self.save_review(call)
        action = review["actions"][0]
        self.assertTrue(action["needs_details"])
        denied = await self.post(
            "actions/preview", call_id=call, actions=[action["id"]]
        )
        self.assertIn("named owner and a transcript line", denied.json()["error"])
        updated = await self.good(
            "actions/review-edit",
            call_id=call,
            id=action["id"],
            line=0,
            text=action["text"],
            owner=action["owner"],
        )
        self.assertFalse(updated["actions"][0]["needs_details"])
        removed = await self.good(
            "actions/review-edit", call_id=call, id=action["id"], remove=True
        )
        self.assertEqual(removed["actions"], [])
        self.assertEqual(self.client_file.read_text(), CLIENT)

    async def test_review_lines_excludes_gap_evidence(self):
        folder = store.call_dir("20261223-090000-abcdef")
        record = {
            "lines": [
                {
                    "id": 0,
                    "clock": "09:00:00",
                    "speaker": "You",
                    "text": "Fictional action.",
                },
                {
                    "id": 1,
                    "clock": "09:00:01",
                    "speaker": "Recording",
                    "text": "[Recording was off for about 1 second]",
                    "gap": True,
                },
            ]
        }
        store.write_atomic(folder / "results.json", json.dumps(record))
        self.assertEqual(set(closeout.review_lines(folder.name)), {0})

    async def test_stop_detects_commitments_with_owner_and_cited_speech(self):
        call = await self.start(participant="Sam")
        await self.add_line("You", "For example, I'll send a fake estimate by Friday.")
        await self.add_line("Them", "If the timing works, I'll book a room by Friday.")
        await self.add_line("You", "What could we take on before our next call?")
        await self.add_line(
            "Them", "I think I'd ask the team for feedback by next Friday."
        )
        await self.add_line("You", "Perfect. Okay.")
        await self.add_line("Them", "Can you send the workshop slides?")
        await self.add_line("You", "Yes, I'll do that.")
        await self.add_line("Them", "That works.")
        await self.add_line(
            "You", "So Jordan, what I'm going to do on Thursday is send the floor plan."
        )
        await self.add_line("Them", "Okay.")
        await self.add_line("You", "Okay, I'll call the venue at 4.15. Thanks.")
        review = await self.save_review(call)
        actions = review["actions"]
        self.assertEqual(
            [a["text"] for a in actions],
            [
                "Ask the team for feedback by next Friday",
                "Send the workshop slides",
                "Send the floor plan",
                "Call the venue at 4.15",
            ],
        )
        self.assertEqual(
            [a["owner"] for a in actions], ["Sam", "Byron", "Byron", "Byron"]
        )
        self.assertEqual(actions[1]["source"]["text"], "Yes, I'll do that.")
        self.assertEqual(
            actions[1]["proposal_source"]["text"], "Can you send the workshop slides?"
        )
        self.assertEqual(self.client_file.read_text(), CLIENT)
        plan = await self.preview(call, [a["id"] for a in actions])
        self.assertEqual(self.client_file.read_text(), CLIENT)
        await self.good("actions/approve", call_id=call, plan=plan["id"])
        self.assertIn("Send the workshop slides", self.client_file.read_text())

    async def test_stop_does_not_guess_the_other_owner(self):
        call = await self.start()
        await self.add_line("Them", "I'll send the workshop agenda by Friday.")
        review = await self.save_review(call)
        (action,) = review["actions"]
        self.assertEqual(action["owner"], "")
        self.assertTrue(action["needs_details"])
        denied = await self.post(
            "actions/preview", call_id=call, actions=[action["id"]]
        )
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(self.client_file.read_text(), CLIENT)

    async def test_changed_target_retry_wrong_client_and_cancellation(self):
        call = await self.start()
        await self.save_review(call)
        plan = await self.preview(call)
        self.client_file.write_text(CLIENT + "\nAnother writer's note.\n")
        denied = await self.post("actions/approve", call_id=call, plan=plan["id"])
        self.assertIn("client file changed", denied.json()["error"])
        self.assertNotIn(closeout.filed_marker(call), self.client_file.read_text())
        newer = await self.preview(call)
        rejected_old = await self.post("actions/approve", call_id=call, plan=plan["id"])
        self.assertEqual(rejected_old.status_code, 400)
        await self.good("actions/client", client="other")
        await self.good("actions/approve", call_id=call, plan=newer["id"])
        self.assertIn("Another writer's note.", self.client_file.read_text())
        self.assertNotIn(closeout.filed_marker(call), self.other.read_text())
        cancel_call = await self.start(client="other")
        await self.save_review(cancel_call)
        cancel_plan = await self.preview(cancel_call)
        await self.good("actions/cancel", call_id=cancel_call)
        self.assertEqual(
            (
                await self.post(
                    "actions/approve", call_id=cancel_call, plan=cancel_plan["id"]
                )
            ).status_code,
            400,
        )
        self.assertNotIn(closeout.filed_marker(cancel_call), self.other.read_text())

    async def test_write_retry_recovers_completed_replace_without_duplication(self):
        call = await self.start()
        await self.save_review(call)
        plan = await self.preview(call)
        original_save = closeout.save_review

        def fail_final_receipt(review):
            if review["status"] == "filed":
                raise OSError("synthetic write error")
            return original_save(review)

        with patch.object(closeout, "save_review", side_effect=fail_final_receipt):
            self.assertEqual(
                (
                    await self.post("actions/approve", call_id=call, plan=plan["id"])
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client_file.read_text().count(closeout.filed_marker(call)), 1
        )
        await self.good("actions/approve", call_id=call, plan=plan["id"])
        self.assertEqual(
            self.client_file.read_text().count(closeout.filed_marker(call)), 1
        )
        self.assertEqual(closeout.read_review(call)["status"], "filed")

    async def test_owner_browser_only_and_path_validation(self):
        saved_cookie = self.owner.cookies.get(security.COOKIE)
        self.owner.cookies.clear()
        for token in (None, security.token("owner"), security.token("coach")):
            headers = self.headers | (
                {"Authorization": f"Bearer {token}"} if token else {}
            )
            response = await self.owner.post(
                "/api/actions/client", json={"client": "sample"}, headers=headers
            )
            self.assertEqual(response.status_code, 401)
        self.owner.cookies.set(security.COOKIE, saved_cookie)
        for headers in (
            {"X-Call-Coach": "1"},
            self.headers | {"Origin": "http://localhost:4800"},
            self.headers | {"Origin": "https://other.invalid"},
            self.headers | {"Host": "other.invalid"},
        ):
            response = await self.owner.post(
                "/api/actions/client", json={"client": "sample"}, headers=headers
            )
            self.assertIn(response.status_code, (403, 421))
        (self.client_folder / "link.md").symlink_to(self.other)
        for key in ("../other", str(self.other), "missing", "link"):
            response = await self.post("actions/client", client=key)
            self.assertEqual(response.status_code, 400)
        self.client_file.write_text(
            CLIENT.replace("# Sample client", "# Sample & Company")
        )
        clients = (await self.owner.get("/api/actions/clients")).json()["result"]
        self.assertNotIn("link", [client["id"] for client in clients])
        self.assertIn({"id": "sample", "name": "Sample & Company"}, clients)
        self.client_file.write_text(CLIENT)
        self.assertEqual(self.client_file.read_text(), CLIENT)
        call = await self.start(client="")
        review = await self.save_review(call)
        self.assertEqual(review["client"], "")
        self.assertEqual(
            (
                await self.post(
                    "actions/preview", call_id=call, recap="No client", actions=[]
                )
            ).status_code,
            400,
        )

    async def test_improvement_log_combines_repeated_signal_and_preserves_private_mode(
        self,
    ):
        call_one = await self.start()
        app.session.lines.append(
            {
                "id": 0,
                "speaker": "Them",
                "text": "Audio gap",
                "failed": True,
                "clock": "09:00:00",
            }
        )
        first = await self.save_review(call_one)
        self.assertEqual(first["findings"][0]["kind"], "Software")
        call_two = await self.start()
        app.session.lines.append(
            {
                "id": 0,
                "speaker": "Them",
                "text": "Audio gap",
                "failed": True,
                "clock": "09:00:00",
            }
        )
        await self.save_review(call_two)
        path = self.support / "improvements.json"
        data = json.loads(path.read_text())
        self.assertEqual(set(data), {"transcription-gap"})
        self.assertEqual(
            set(data["transcription-gap"]["occurrences"]), {call_one, call_two}
        )
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class ActionsTests(unittest.TestCase):
    def test_candidate_keeps_decimal_time(self):
        context = closeout.new_context()
        line = {
            "id": 0,
            "speaker": "You",
            "text": "I'll call the venue at 4.15. Thanks.",
        }
        closeout.observe(context, line, "example", date(2026, 11, 25))
        self.assertEqual(context["candidates"][0]["text"], "Call the venue at 4.15")

    def test_tentative_speech_stays_out_and_edits_survive_later_transcript_revision(
        self,
    ):
        context = closeout.new_context()
        base = {
            "id": 0,
            "speaker": "You",
            "text": "I'll try to send the revised forecast.",
        }
        day = date(2026, 11, 25)
        closeout.observe(context, base, "example", day)
        self.assertFalse(context["candidates"])
        closeout.observe(
            context,
            dict(base, text="I'll send the revised forecast by Friday."),
            "example",
            day,
        )
        kept = context["candidates"][0]
        self.assertEqual(kept["due"], "2026-11-27")
        kept.update(text="Send the final forecast", decision="kept")
        closeout.observe(
            context,
            dict(base, text="I'll send the revised forecast on Monday."),
            "example",
            day,
        )
        self.assertEqual(
            [a["text"] for a in context["candidates"]], ["Send the final forecast"]
        )
        markup = "![remote](https://example.invalid/private) | <img src='https://example.invalid'>"
        self.assertNotIn("![", closeout.safe(markup))
        self.assertNotIn("<img", closeout.safe(markup))
