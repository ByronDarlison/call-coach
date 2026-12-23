"""The replay script prints only allowlisted lines and never the invented sentinel."""

import asyncio
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SENTINEL = "ZZSENTINELZZ"
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "replay_call.py"


def load():
    spec = importlib.util.spec_from_file_location("replay_call", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def asked_state(dirty=False):
    payload = state(dirty)
    payload["lines"] = [
        {
            "id": 0,
            "speaker": "You",
            "text": f"Who owns the weekly plan for the whole team this year? {SENTINEL}",
            "start": 0.0,
            "end": 1.0,
        }
    ]
    return payload


def state(dirty=False):
    question = {
        "number": 1,
        "text": f"Who owns the weekly plan? {SENTINEL}",
        "section": "Opening",
        "status": "answered" if dirty else "open",
        "decided_by": "jev" if dirty else None,
        "asked": dirty,
        "asked_line": 0 if dirty else None,
    }
    body = {
        "questions": [question],
        "names": [SENTINEL],
        "loose": [{"key_": "f1", "text": SENTINEL, "source": "live", "status": "open"}]
        if dirty
        else [],
        "lines": [
            {
                "id": 0,
                "speaker": "You",
                "text": f"Hello there {SENTINEL}",
                "start": 0.0,
                "end": 1.0,
            }
        ],
        "started": "2099-01-01T00:00:00",
    }
    return body


def recorded_call(model="m", started="2020-01-01T00:00:00", lines=None):
    """A saved call from Session.record(). The model lives in usage. The host is not stored."""
    from datetime import datetime

    import callcoach.app as appmod
    from callcoach.app import Session
    from callcoach.questions import Question

    appmod.jev = None
    session = Session()
    session.call_id = "invented"
    session.title = "Invented"
    session.questions_path = Path("invented.md")
    session.state = "saved"
    session.started = (
        datetime.fromisoformat(started) if isinstance(started, str) else None
    )
    session.questions = [
        Question(number=1, text="Who owns the weekly plan?", section="Opening")
    ]
    session.lines = list(lines or [])
    session.usage = {
        "attempts": 0,
        "requests": 0,
        "failed": 0,
        "missing_usage": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "by_purpose": {},
        "estimated_cost_usd": 0.0,
        "cost_complete": True,
        "price_per_million_input": 0.0,
        "model": model,
        "scoring": "2026-12-11.1",
    }
    return session.record()


def replay_record(payload, mtime=None, model="m"):
    import os

    with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
        folder = Path(folder)
        state_path = folder / "state.json"
        state_path.write_text(json.dumps(payload), encoding="utf-8")
        cfg = folder / "config.json"
        cfg.write_text(
            json.dumps(
                {"jev": {"url": "https://broker.example/v1/systemone", "model": model}}
            )
            + "\n",
            encoding="utf-8",
        )
        if mtime is not None:
            os.utime(cfg, (mtime, mtime))
        env = os_env(None)
        env["CALL_COACH_CONFIG"] = str(cfg)
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(state_path), "--planned-minutes", "30"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )


def run(payload, extra=None, env=None):
    with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
        path = Path(folder) / "state.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        command = [sys.executable, str(SCRIPT), str(path), "--planned-minutes", "30"]
        if extra:
            command.extend(extra)
        child = os_env(env)
        return subprocess.run(
            command, cwd=ROOT, capture_output=True, text=True, env=child, check=False
        )


def os_env(extra):
    import os

    env = dict(os.environ)
    env["CALL_COACH_REPLAY_STUB"] = "1"
    env["CALL_COACH_CONFIG"] = str(ROOT / "tests" / "invented-config.json")
    env.pop("CALL_COACH_DEBUG_AUDIO", None)
    if extra:
        env.update(extra)
    return env


class ReplayScriptTests(unittest.TestCase):
    def test_success_output_is_allowlisted(self):
        module = load()
        result = run(asked_state(), env={"CALL_COACH_REPLAY_STUB": "match"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(SENTINEL, result.stdout)
        self.assertNotIn(SENTINEL, result.stderr)
        for line in result.stdout.splitlines():
            self.assertTrue(
                any(__import__("re").match(pat, line) for pat in module.ALLOW), line
            )

    def test_forced_exception_hides_the_message(self):
        result = run(state(), env={"CALL_COACH_REPLAY_STUB": "explode"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("RESULT ERROR class=RuntimeError", result.stdout)
        self.assertNotIn("stub failure", result.stdout)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)

    def test_malformed_state(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            path = Path(folder) / "state.json"
            path.write_text("{", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path), "--planned-minutes", "30"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                env=os_env({"CALL_COACH_REPLAY_STUB": "1"}),
                check=False,
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("RESULT ERROR class=JSONDecodeError", result.stdout)
        self.assertNotIn("{", result.stdout)

    def test_cap_abort(self):
        result = run(state(), env={"REPLAY_MAX_ATTEMPTS": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("RESULT ABORT", result.stdout)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)

    def test_trace_lines_match_allowlist(self):
        module = load()
        payload = state()
        payload["lines"] = [
            {
                "id": 0,
                "speaker": "You",
                "text": f"Who owns the weekly plan for the whole team this year? {SENTINEL}",
                "start": 0.0,
                "end": 1.0,
            }
        ]
        result = run(
            payload, extra=["--trace", "1"], env={"CALL_COACH_REPLAY_STUB": "match"}
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        traces = [
            line for line in result.stdout.splitlines() if line.startswith("TRACE ")
        ]
        self.assertTrue(traces)
        for line in traces:
            self.assertTrue(__import__("re").match(module.ALLOW[-2], line), line)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)

    def test_gap_is_not_replayed_as_speech(self):
        import os
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        from callcoach import app

        module = load()
        payload = asked_state()
        payload["lines"].extend(
            [
                {
                    "id": 1,
                    "speaker": "Recording",
                    "text": "[Recording was off for about 1 second]",
                    "start": 1.1,
                    "end": 2.1,
                    "gap": True,
                },
                {
                    "id": 2,
                    "speaker": "Them",
                    "text": "Fictional answer.",
                    "start": 3.0,
                    "end": 4.0,
                },
            ]
        )
        with (
            patch.dict(os.environ, os_env({"CALL_COACH_REPLAY_STUB": "match"})),
            patch.multiple(
                app, session=app.Session(), pipeline=None, jev=None, cache={}
            ),
            patch.object(app, "review_line", wraps=app.review_line) as review,
            redirect_stdout(StringIO()),
        ):
            asyncio.run(module._run(app, payload, 30, None))
            self.assertEqual(
                [call.args[0]["id"] for call in review.await_args_list], [0, 2]
            )
            self.assertTrue(app.session.lines[1]["gap"])
            self.assertEqual(app.session.lines[2]["id"], 2)

    def test_replay_resets_history(self):
        clean = run(asked_state(False), env={"CALL_COACH_REPLAY_STUB": "match"})
        dirty = run(asked_state(True), env={"CALL_COACH_REPLAY_STUB": "match"})
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(dirty.returncode, 0, dirty.stdout + dirty.stderr)
        clean_q = [line for line in clean.stdout.splitlines() if line.startswith("Q ")]
        dirty_q = [line for line in dirty.stdout.splitlines() if line.startswith("Q ")]
        self.assertEqual(clean_q, dirty_q)
        self.assertNotIn(SENTINEL, clean.stdout + dirty.stdout)

    def test_open_window_lens_reaches_the_last_line(self):
        payload = asked_state()
        payload["lines"].extend(
            [
                {
                    "id": 1,
                    "speaker": "Them",
                    "text": f"The owner is {SENTINEL}",
                    "start": 2.0,
                    "end": 3.0,
                },
                {
                    "id": 2,
                    "speaker": "Them",
                    "text": f"Still talking {SENTINEL}",
                    "start": 4.0,
                    "end": 5.0,
                },
            ]
        )
        result = run(payload, env={"CALL_COACH_REPLAY_STUB": "match"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        question = next(
            line for line in result.stdout.splitlines() if line.startswith("Q n=1 ")
        )
        self.assertIn("lens=3", question)
        self.assertIn("COUNT ticks_auto=", result.stdout)
        self.assertIn("COUNT ticks_checked=", result.stdout)
        self.assertIn("COUNT scope_blocked_offers=", result.stdout)
        self.assertIn("COUNT late_answer_offers=", result.stdout)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)

    def test_generic_counts_split_listed_from_off_list(self):
        payload = state()
        payload["lines"] = [
            {
                "id": 0,
                "speaker": "You",
                "text": "Can you see my screen?",
                "start": 0.0,
                "end": 1.0,
            }
        ]
        listed = run(payload, env={"CALL_COACH_REPLAY_STUB": "match"})
        self.assertEqual(listed.returncode, 1, listed.stdout + listed.stderr)
        self.assertIn("COUNT generic_listed=0", listed.stdout)
        self.assertIn("COUNT generic_followup=0", listed.stdout)
        self.assertIn("COUNT generic_offlist=0", listed.stdout)
        off = run(payload, env={"CALL_COACH_REPLAY_STUB": "offlist"})
        self.assertIn("COUNT generic_listed=0", off.stdout)
        self.assertIn("COUNT generic_followup=0", off.stdout)
        self.assertIn("COUNT generic_offlist=1", off.stdout)
        self.assertNotIn("COUNT generic_matches=", listed.stdout + off.stdout)
        self.assertNotIn(SENTINEL, listed.stdout + off.stdout)

    def test_every_tally_count_prints_when_the_gate_fails(self):
        import re

        from callcoach.app import off_topic_tally

        module = load()
        counts = off_topic_tally([])
        self.assertIn("tick_window_over_cap", counts)
        self.assertNotIn("tick_window_over_60", counts)
        for name in counts:
            line = f"COUNT {name}=1"
            self.assertTrue(any(re.match(pat, line) for pat in module.ALLOW), line)
        failing = dict(counts)
        failing["tick_window_over_cap"] = 1
        self.assertFalse(all(value == 0 for value in failing.values()))
        visible = "COUNT tick_window_over_cap=1"
        self.assertTrue(any(re.match(pat, visible) for pat in module.ALLOW), visible)

    def test_settings_load_and_jev_off(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            folder = Path(folder)
            cfg = folder / "config.json"
            secret = folder / "missing-broker-secret"
            cfg.write_text(
                json.dumps(
                    {
                        "jev": {
                            "url": "https://broker.example/v1/systemone",
                            "broker_secret_file": str(secret),
                        }
                    }
                ),
                encoding="utf-8",
            )
            before = cfg.read_bytes()
            state_path = folder / "state.json"
            state_path.write_text(json.dumps(state()), encoding="utf-8")
            env = os_env(None)
            env.pop("CALL_COACH_REPLAY_STUB", None)
            env["CALL_COACH_CONFIG"] = str(cfg)
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    str(state_path),
                    "--planned-minutes",
                    "30",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            unchanged = cfg.read_bytes() == before
        self.assertTrue(unchanged)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("RESULT ERROR class=JevOff", result.stdout)
        self.assertNotIn("RuntimeError", result.stdout)
        self.assertNotIn("broker.example", result.stdout)
        self.assertNotIn("missing-broker-secret", result.stdout)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)
        self.assertIn("COUNT settings_loaded=1", result.stdout)
        results = [
            line for line in result.stdout.splitlines() if line.startswith("RESULT ")
        ]
        self.assertEqual(results, ["RESULT ERROR class=JevOff"])

    def test_engaged_fails_expect_when_no_request(self):
        payload = state()
        payload["lines"] = []
        result = run(payload, extra=["--expect", "1"])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("GATE engaged FAIL", result.stdout)
        self.assertIn("GATE expect FAIL", result.stdout)
        self.assertNotIn("GATE expect PASS", result.stdout)
        self.assertNotIn("GATE engaged PASS", result.stdout)

    def test_guard_aborts_on_changed_host_and_body(self):
        module = load()
        self.assertEqual(
            module._live_body_keys(), frozenset({"model", "state", "questions"})
        )
        from callcoach import app

        saved = dict(app.config)
        try:
            app.config.clear()
            app.config.update({"jev": {"url": "https://broker.example/v1/systemone"}})
            self.assertEqual(module._settings_host(app), "broker.example")
        finally:
            app.config.clear()
            app.config.update(saved)

        posted = []

        class Client:
            async def post(self, url, **kwargs):
                posted.append(url)
                return {"ok": True}

        class StandIn:
            def __init__(self):
                self.url = "https://broker.example/v1/systemone"
                self.client = Client()
                self.model = "m"
                self.stats = type("S", (), {"input_tokens": 0, "missing_usage": 0})()

            async def _ask(self, purpose, state, questions):
                body = {"model": self.model, "state": state, "questions": questions}
                return await self.client.post(self.url, json=body)

        stand = StandIn()
        module._guard(stand, "broker.example", module._live_body_keys())
        asyncio.run(stand._ask("answers", "s", {}))
        self.assertEqual(len(posted), 1)
        stand.url = "https://elsewhere.example/v1/systemone"
        with self.assertRaises(module.ReplayAbort):
            asyncio.run(stand._ask("answers", "s", {}))
        self.assertEqual(len(posted), 1)
        with self.assertRaises(module.ReplayAbort):
            asyncio.run(
                stand.client.post(
                    "https://broker.example/v1/systemone",
                    json={"model": "m", "state": "s", "extra": 1},
                )
            )
        self.assertEqual(len(posted), 1)

    def test_req_lines_match_allowlist(self):
        import re

        module = load()
        result = run(state())
        reqs = [line for line in result.stdout.splitlines() if line.startswith("REQ ")]
        self.assertEqual(len(reqs), len(module.KNOWN_PURPOSES))
        pattern = next(pat for pat in module.ALLOW if "COUNT|REQ" in pat)
        for line in reqs:
            self.assertTrue(re.match(pattern, line), line)
        names = {line.split()[1].split("=")[0] for line in reqs}
        self.assertEqual(
            names, {module._req_name(purpose) for purpose in module.KNOWN_PURPOSES}
        )

    def test_caps_cannot_rise_above_the_ceiling(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("REPLAY_MAX_ATTEMPTS", "REPLAY_MAX_TOKENS")
        }
        try:
            os.environ["REPLAY_MAX_ATTEMPTS"] = "999999"
            os.environ["REPLAY_MAX_TOKENS"] = "99999999"
            module._apply_caps()
            self.assertEqual(module.MAX_ATTEMPTS, 4000)
            self.assertEqual(module.MAX_INPUT_TOKENS, 25000000)
            os.environ["REPLAY_MAX_ATTEMPTS"] = "10"
            os.environ["REPLAY_MAX_TOKENS"] = "100"
            module._apply_caps()
            self.assertEqual(module.MAX_ATTEMPTS, 10)
            self.assertEqual(module.MAX_INPUT_TOKENS, 100)
            os.environ["REPLAY_MAX_ATTEMPTS"] = "0"
            module._apply_caps()
            self.assertEqual(module.MAX_ATTEMPTS, 0)
            os.environ["REPLAY_MAX_ATTEMPTS"] = "nope"
            module._apply_caps()
            self.assertEqual(module.MAX_ATTEMPTS, 4000)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            module._apply_caps()

    def test_token_and_missing_usage_stop_at_the_limit(self):
        module = load()
        module._settings_before = "ready"
        module.MAX_ATTEMPTS = 4000
        module.MAX_INPUT_TOKENS = 25000000

        def jev(tokens, missing):
            stats = type("S", (), {"input_tokens": tokens, "missing_usage": missing})()
            return type("J", (), {"stats": stats})()

        module._attempts = 0
        module._check_caps(jev(24999999, 49))
        module._attempts = 0
        with self.assertRaises(module.ReplayAbort):
            module._check_caps(jev(25000000, 0))
        module._attempts = 0
        with self.assertRaises(module.ReplayAbort):
            module._check_caps(jev(0, 50))

    def _posting_client(self, module, folder):
        import os

        posted = []
        cfg = Path(folder) / "config.json"
        cfg.write_text(
            '{"jev": {"url": "https://broker.example/v1/systemone", "model": "m"}}\n',
            encoding="utf-8",
        )
        os.environ["CALL_COACH_CONFIG"] = str(cfg)
        os.environ.pop("CALL_COACH_REPLAY_STUB", None)
        module._settings_before = None
        module._settings_dirty = False
        module._provenance_recorded = 0
        module._provenance_established = 0
        module._provenance_said = False
        module._recorded_host = None
        module._recorded_model = None
        module._remember_settings()

        class Client:
            async def post(self, url, **kwargs):
                posted.append(url)
                return {"ok": True}

        class StandIn:
            def __init__(self):
                self.url = "https://broker.example/v1/systemone"
                self.client = Client()
                self.model = "m"
                self.stats = type("S", (), {"input_tokens": 0, "missing_usage": 0})()

            async def _ask(self, purpose, state, questions):
                body = {"model": self.model, "state": state, "questions": questions}
                return await self.client.post(self.url, json=body)

        stand = StandIn()
        module._guard(stand, "broker.example", module._live_body_keys())
        return cfg, posted, stand

    def test_settings_changed_before_the_first_post_sends_nothing(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                cfg, posted, stand = self._posting_client(module, folder)
                cfg.write_text(
                    '{"jev": {"url": "https://broker.example/v1/systemone", "model": "other"}}\n',
                    encoding="utf-8",
                )
                with self.assertRaises(module.ReplayAbort):
                    asyncio.run(stand._ask("answers", "s", {}))
                self.assertEqual(posted, [])
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_settings_changed_between_posts_sends_no_further_post(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                cfg, posted, stand = self._posting_client(module, folder)
                asyncio.run(stand._ask("answers", "s", {}))
                self.assertEqual(len(posted), 1)
                cfg.write_text(
                    '{"jev": {"url": "https://broker.example/v1/systemone", "model": "other"}}\n',
                    encoding="utf-8",
                )
                with self.assertRaises(module.ReplayAbort):
                    asyncio.run(stand._ask("answers", "s", {}))
                self.assertEqual(len(posted), 1)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_settings_changed_and_restored_does_not_pass(self):
        import logging
        import os

        module = load()
        captured = []
        original_emit = module.emit

        def wrapped(line):
            captured.append(line)
            original_emit(line)

        module.emit = wrapped
        saved = {
            name: os.environ.get(name)
            for name in (
                "CALL_COACH_HOME",
                "CALL_COACH_CLIENTS_DIR",
                "CALL_COACH_CONFIG",
                "CALL_COACH_REPLAY_STUB",
            )
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                folder = Path(folder)
                path = folder / "state.json"
                path.write_text(json.dumps(state()), encoding="utf-8")
                cfg = folder / "config.json"
                original = '{"jev": {"url": "https://broker.example/v1/systemone", "model": "m"}}\n'
                cfg.write_text(original, encoding="utf-8")
                os.environ["CALL_COACH_CONFIG"] = str(cfg)
                os.environ["CALL_COACH_REPLAY_STUB"] = "1"

                async def fake(app_, state_body, planned, traced):
                    cfg.write_text(original + "\n", encoding="utf-8")
                    try:
                        module._note_settings()
                    finally:
                        cfg.write_text(original, encoding="utf-8")
                    return {
                        "generic": {"listed": 0, "followup": 0, "offlist": 0},
                        "closing_before": 0,
                        "settings_loaded": 1,
                    }

                module._run = fake
                code = module.main([str(path), "--planned-minutes", "30"])
                self.assertEqual(code, 1)
                self.assertIn("RESULT ABORT", captured)
                self.assertNotIn("RESULT PASS", captured)
                self.assertTrue(module._settings_dirty)
                with self.assertRaises(module.ReplayAbort):
                    module._note_settings()
        finally:
            module.emit = original_emit
            logging.disable(logging.NOTSET)
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_unrecorded_provenance_prints_zero(self):
        result = run(state())
        self.assertIn("COUNT provenance_recorded=0", result.stdout)
        self.assertIn("COUNT provenance_established=1", result.stdout)
        self.assertNotIn("RESULT ABORT", result.stdout)

    def test_recorded_provenance_mismatch_aborts_before_a_post(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                _cfg, posted, stand = self._posting_client(module, folder)
                module._read_provenance(
                    {"sends_text_to": "elsewhere.example", "usage": {"model": "m"}}
                )
                with self.assertRaises(module.ReplayAbort):
                    asyncio.run(stand._ask("answers", "s", {}))
                self.assertEqual(posted, [])
                self.assertEqual(module._provenance_recorded, 1)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def _assert_no_requests(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("RESULT ABORT", result.stdout)
        self.assertNotIn("RESULT PASS", result.stdout)
        self.assertNotIn("USAGE ", result.stdout)
        self.assertFalse(
            any(line.startswith("REQ ") for line in result.stdout.splitlines())
        )

    def test_recorded_model_mismatch_sends_nothing(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                cfg, posted, stand = self._posting_client(module, folder)
                os.utime(cfg, (1_000_000_000, 1_000_000_000))
                body = recorded_call(model="other", started="2020-01-01T00:00:00")
                self.assertNotIn("sends_text_to", body)
                self.assertEqual(body["usage"]["model"], "other")
                module._read_provenance(body)
                module._establish_provenance(body)
                self.assertEqual(module._provenance_established, 1)
                with self.assertRaises(module.ReplayAbort):
                    asyncio.run(stand._ask("answers", "s", {}))
                self.assertEqual(posted, [])
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        result = replay_record(
            recorded_call(model="other", started="2020-01-01T00:00:00"),
            mtime=1_000_000_000,
        )
        self._assert_no_requests(result)

    def test_settings_modified_after_call_start_sends_nothing(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                _cfg, posted, _stand = self._posting_client(module, folder)
                body = recorded_call(model="m", started="2000-01-01T00:00:00")
                module._read_provenance(body)
                with self.assertRaises(module.ReplayAbort):
                    module._establish_provenance(body)
                self.assertEqual(posted, [])
                self.assertEqual(module._provenance_established, 0)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        result = replay_record(recorded_call(model="m", started="2000-01-01T00:00:00"))
        self.assertIn("COUNT provenance_established=0", result.stdout)
        self._assert_no_requests(result)

    def test_unreadable_start_time_sends_nothing(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                _cfg, posted, _stand = self._posting_client(module, folder)
                body = recorded_call(model="m", started=None)
                self.assertIsNone(body["started"])
                module._read_provenance(body)
                with self.assertRaises(module.ReplayAbort):
                    module._establish_provenance(body)
                self.assertEqual(posted, [])
                self.assertEqual(module._provenance_established, 0)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        result = replay_record(
            recorded_call(model="m", started=None), mtime=1_000_000_000
        )
        self.assertIn("COUNT provenance_established=0", result.stdout)
        self._assert_no_requests(result)

    def test_matching_model_and_older_settings_proceed(self):
        import os

        module = load()
        saved = {
            name: os.environ.get(name)
            for name in ("CALL_COACH_CONFIG", "CALL_COACH_REPLAY_STUB")
        }
        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                cfg, posted, stand = self._posting_client(module, folder)
                os.utime(cfg, (1_000_000_000, 1_000_000_000))
                body = recorded_call(model="m", started="2020-01-01T00:00:00")
                self.assertEqual(body["usage"]["model"], "m")
                self.assertNotIn("sends_text_to", body)
                module._read_provenance(body)
                module._establish_provenance(body)
                module._note_provenance()
                asyncio.run(stand._ask("answers", "s", {}))
                self.assertEqual(len(posted), 1)
                self.assertEqual(module._provenance_established, 1)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        lines = [
            {
                "id": 0,
                "speaker": "You",
                "text": "Who owns the weekly plan?",
                "start": 0.0,
                "end": 1.0,
            }
        ]
        result = replay_record(
            recorded_call(model="m", started="2020-01-01T00:00:00", lines=lines),
            mtime=1_000_000_000,
        )
        self.assertIn("COUNT provenance_established=1", result.stdout)
        self.assertNotIn("RESULT ABORT", result.stdout)
        self.assertNotIn("requests=0", result.stdout)

    def test_settings_must_be_hashed_before_a_request(self):
        module = load()
        module._settings_before = None
        with self.assertRaises(module.ReplayAbort):
            module._require_settings()
        module._settings_before = "ready"
        module._require_settings()

    def test_stop_abort_ends_the_run(self):
        result = run(state(), env={"CALL_COACH_REPLAY_STUB": "abort"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("RESULT ABORT", result.stdout)
        self.assertNotIn("RESULT PASS", result.stdout)

    def test_reset_clears_nested_followups(self):
        from callcoach import app
        from callcoach.questions import Followup, Question

        module = load()
        parent = Question(number=1, text="Who owns the weekly plan?", section="Opening")
        child = Followup(text="What did you mean by that?", key_="1.1")
        child.status = "answered"
        child.manual = True
        child.decided_by = "you"
        child.decision_lines = [1]
        child.windows = [[0, 1]]
        parent.followups.append(child)
        app.session = app.Session()
        app.session.questions = [parent]
        app.session.scoring_events = [object()]
        module._reset(app, [parent])
        self.assertEqual(child.status, "open")
        self.assertFalse(child.manual)
        self.assertIsNone(child.decided_by)
        self.assertEqual(child.decision_lines, [])
        self.assertEqual(child.windows, [])
        self.assertEqual(app.session.scoring_events, [])

    def test_main_is_not_pass_when_a_mandatory_gate_fails(self):
        import logging
        import os

        from callcoach.questions import Question

        module = load()
        captured = []
        original = module.emit

        def wrapped(line):
            captured.append(line)
            original(line)

        module.emit = wrapped
        saved_env = {
            name: os.environ.get(name)
            for name in (
                "CALL_COACH_HOME",
                "CALL_COACH_CLIENTS_DIR",
                "CALL_COACH_CONFIG",
                "CALL_COACH_REPLAY_STUB",
            )
        }

        def install(mutate):
            async def fake(app_, state, planned, traced):
                question = Question(
                    number=1, text="Who owns the weekly plan?", section="Opening"
                )
                app_.session = app_.Session()
                app_.session.questions = [question]
                question.windows = [[0, 1]]

                class Jev:
                    def usage(self):
                        return {
                            "attempts": 1,
                            "requests": 1,
                            "failed": 0,
                            "missing_usage": 0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "by_purpose": {},
                            "estimated_cost_usd": 0,
                        }

                app_.jev = Jev()
                stats = {
                    "generic": {"listed": 0, "followup": 0, "offlist": 0},
                    "closing_before": 0,
                    "settings_loaded": 1,
                }
                mutate(app_, stats)
                return stats

            module._run = fake

        try:
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                path = Path(folder) / "state.json"
                path.write_text(json.dumps(state()), encoding="utf-8")
                config = Path(folder) / "config.json"
                config.write_text("{}\n", encoding="utf-8")
                os.environ["CALL_COACH_CONFIG"] = str(config)
                os.environ["CALL_COACH_REPLAY_STUB"] = "1"
                cases = {
                    "baseline": lambda app_, stats: None,
                    "generic": lambda app_, stats: stats["generic"].__setitem__(
                        "listed", 1
                    ),
                    "closing": lambda app_, stats: stats.__setitem__(
                        "closing_before", 1
                    ),
                    "config": lambda app_, stats: config.write_text(
                        "{}\n ", encoding="utf-8"
                    ),
                    "state": lambda app_, stats: path.write_text(
                        path.read_text(encoding="utf-8") + "\n", encoding="utf-8"
                    ),
                    "dropped": lambda app_, stats: module.emit("not-allowlisted"),
                    "tally": lambda app_, stats: (
                        setattr(app_.session.questions[0], "status", "answered"),
                        setattr(app_.session.questions[0], "decided_by", "jev"),
                    ),
                }
                results = {}
                for name, mutate in cases.items():
                    if name == "config":
                        config.write_text("{}\n", encoding="utf-8")
                    captured.clear()
                    install(mutate)
                    code = module.main([str(path), "--planned-minutes", "30"])
                    results[name] = (
                        code,
                        [line for line in captured if line.startswith("RESULT")],
                    )
                self.assertEqual(results["baseline"][1], ["RESULT PASS"], results)
                for name in (
                    "generic",
                    "closing",
                    "config",
                    "state",
                    "dropped",
                    "tally",
                ):
                    self.assertNotIn("RESULT PASS", results[name][1], name)
                    self.assertNotEqual(results[name][0], 0, name)
        finally:
            module.emit = original
            logging.disable(logging.NOTSET)
            for name, value in saved_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


if __name__ == "__main__":
    unittest.main()
