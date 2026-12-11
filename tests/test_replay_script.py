"""The replay script prints only allowlisted lines and never the invented sentinel."""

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
        result = run(state())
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
        clean = run(state(False))
        dirty = run(state(True))
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertEqual(dirty.returncode, 0, dirty.stdout + dirty.stderr)
        clean_q = [line for line in clean.stdout.splitlines() if line.startswith("Q ")]
        dirty_q = [line for line in dirty.stdout.splitlines() if line.startswith("Q ")]
        self.assertEqual(clean_q, dirty_q)
        self.assertNotIn(SENTINEL, clean.stdout + dirty.stdout)


if __name__ == "__main__":
    unittest.main()
