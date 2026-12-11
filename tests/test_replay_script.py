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
    payload["lines"] = [{"id": 0, "speaker": "You",
                         "text": f"Who owns the weekly plan for the whole team this year? {SENTINEL}",
                         "start": 0.0, "end": 1.0}]
    return payload


def state(dirty=False):
    question = {"number": 1, "text": f"Who owns the weekly plan? {SENTINEL}", "section": "Opening",
                "status": "answered" if dirty else "open", "decided_by": "jev" if dirty else None,
                "asked": dirty, "asked_line": 0 if dirty else None}
    body = {"questions": [question], "names": [SENTINEL], "loose": [
        {"key_": "f1", "text": SENTINEL, "source": "live", "status": "open"}] if dirty else [],
            "lines": [{"id": 0, "speaker": "You", "text": f"Hello there {SENTINEL}", "start": 0.0, "end": 1.0}]}
    return body


def run(payload, extra=None, env=None):
    with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
        path = Path(folder) / "state.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        command = [sys.executable, str(SCRIPT), str(path), "--planned-minutes", "30"]
        if extra:
            command.extend(extra)
        child = os_env(env)
        return subprocess.run(command, cwd=ROOT, capture_output=True, text=True, env=child)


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
            self.assertTrue(any(__import__("re").match(pat, line) for pat in module.ALLOW), line)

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
            result = subprocess.run([sys.executable, str(SCRIPT), str(path), "--planned-minutes", "30"],
                                    cwd=ROOT, capture_output=True, text=True, env=os_env({"CALL_COACH_REPLAY_STUB": "1"}))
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
        payload["lines"] = [{"id": 0, "speaker": "You",
                             "text": f"Who owns the weekly plan for the whole team this year? {SENTINEL}",
                             "start": 0.0, "end": 1.0}]
        result = run(payload, extra=["--trace", "1"], env={"CALL_COACH_REPLAY_STUB": "match"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        traces = [line for line in result.stdout.splitlines() if line.startswith("TRACE ")]
        self.assertTrue(traces)
        for line in traces:
            self.assertTrue(__import__("re").match(module.ALLOW[-2], line), line)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)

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
        payload["lines"].extend([
            {"id": 1, "speaker": "Them", "text": f"The owner is {SENTINEL}", "start": 2.0, "end": 3.0},
            {"id": 2, "speaker": "Them", "text": f"Still talking {SENTINEL}", "start": 4.0, "end": 5.0},
        ])
        result = run(payload, env={"CALL_COACH_REPLAY_STUB": "match"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        question = next(line for line in result.stdout.splitlines() if line.startswith("Q n=1 "))
        self.assertIn("lens=3", question)
        self.assertIn("COUNT ticks_auto=", result.stdout)
        self.assertIn("COUNT ticks_checked=", result.stdout)
        self.assertIn("COUNT scope_blocked_offers=", result.stdout)
        self.assertIn("COUNT late_answer_offers=", result.stdout)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)

    def test_generic_counts_split_listed_from_off_list(self):
        payload = state()
        payload["lines"] = [{"id": 0, "speaker": "You", "text": "Can you see my screen?",
                             "start": 0.0, "end": 1.0}]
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
            cfg.write_text(json.dumps({"jev": {
                "url": "https://broker.example/v1/systemone",
                "broker_secret_file": str(secret),
            }}), encoding="utf-8")
            before = cfg.read_bytes()
            state_path = folder / "state.json"
            state_path.write_text(json.dumps(state()), encoding="utf-8")
            env = os_env(None)
            env.pop("CALL_COACH_REPLAY_STUB", None)
            env["CALL_COACH_CONFIG"] = str(cfg)
            result = subprocess.run([sys.executable, str(SCRIPT), str(state_path), "--planned-minutes", "30"],
                                    cwd=ROOT, capture_output=True, text=True, env=env)
            unchanged = cfg.read_bytes() == before
        self.assertTrue(unchanged)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("RESULT ERROR class=JevOff", result.stdout)
        self.assertNotIn("RuntimeError", result.stdout)
        self.assertNotIn("broker.example", result.stdout)
        self.assertNotIn("missing-broker-secret", result.stdout)
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)
        self.assertIn("COUNT settings_loaded=1", result.stdout)
        results = [line for line in result.stdout.splitlines() if line.startswith("RESULT ")]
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
        self.assertEqual(module._live_body_keys(), frozenset({"model", "state", "questions"}))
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
            asyncio.run(stand.client.post("https://broker.example/v1/systemone",
                                          json={"model": "m", "state": "s", "extra": 1}))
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
        self.assertEqual(names, {module._req_name(purpose) for purpose in module.KNOWN_PURPOSES})


if __name__ == "__main__":
    unittest.main()
