"""Live coaching counts. Invented lines only. The strip stays empty until config names a count."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from callcoach import app, score

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "callcoach" / "static" / "index.html"
SCRIPT = ROOT / "scripts" / "check_live_counts.py"

SECRET = "zebracallword"


def you(text, start=None, end=None):
    line = {"speaker": "You", "text": text}
    if start is not None:
        line["start"] = start
    if end is not None:
        line["end"] = end
    return line


def them(text, start=None, end=None):
    line = {"speaker": "Them", "text": text}
    if start is not None:
        line["start"] = start
    if end is not None:
        line["end"] = end
    return line


class CountTests(unittest.TestCase):
    def test_each_count_on_invented_lines(self):
        call = {
            "lines": [
                you("Sounds fair, right?"),
                you("Don't you think the plan slipped?"),
                you("What changed? Who noticed?"),
                you("And what else?"),
                you("And what else? And what else?"),
                you("Why did it stall?"),
                you("The reason why is cost."),
                them("Why not? And what else?"),
                them("Is that right?"),
            ],
            "planned_minutes": 60,
        }
        self.assertEqual(score.right_leading_count(call), 2)
        self.assertEqual(score.two_question_count(call), 2)
        self.assertEqual(score.and_what_else_count(call), 3)
        self.assertEqual(score.repeated_why_count(call), 1)
        self.assertIsNone(score.talk_share_percent({"lines": []}))
        share = {"lines": [you("one two"), them("three four five six")]}
        self.assertEqual(score.talk_share_percent(share), 33)

    def test_a_line_that_is_both_leading_and_right_counts_once(self):
        call = {
            "lines": [you("Don't you think it slipped, right?"), you("What changed?")]
        }
        self.assertEqual(score.right_leading_count(call), 1)

    def test_counts_grow_as_lines_are_added(self):
        call = {"lines": [you("How did the week go?")]}
        self.assertEqual(score.repeated_why_count(call), 0)
        self.assertEqual(score.two_question_count(call), 0)
        call["lines"].append(you("Why did it stall? And why there?"))
        self.assertEqual(score.repeated_why_count(call), 1)
        self.assertEqual(score.two_question_count(call), 1)

    def test_talked_over_and_interruptions_use_overlap_once_per_line(self):
        quiet = {
            "lines": [
                them("the answer is still going", 0, 8),
                you("after they finished", 8, 11),
            ]
        }
        self.assertEqual(score.talked_over_count(quiet), 0)
        overlapped = {
            "lines": [
                them("first answer continues here", 0, 8),
                them("second answer continues here", 1, 9),
                you("I jumped in", 3, 5),
                you("after they finished", 9, 12),
                you("no timing on this line"),
            ]
        }
        self.assertEqual(score.talked_over_count(overlapped), 1)
        before = {
            "lines": [you("I started first", 0, 2), them("then they answered", 1, 6)]
        }
        self.assertEqual(score.talked_over_count(before), 0)

    def test_minutes_over_uses_the_live_clock_or_the_latest_line_end(self):
        call = {"lines": [you("hello there", end=10)], "planned_minutes": 60}
        self.assertEqual(score.minutes_over_count(call), 0)
        self.assertEqual(score.minutes_over_count(call, now=52 * 60), 0)
        self.assertEqual(score.minutes_over_count(call, now=61 * 60), 1)
        self.assertEqual(
            score.minutes_over_count(
                {"lines": [you("hello", end=66 * 60)], "planned_minutes": 60}
            ),
            6,
        )
        self.assertIsNone(score.minutes_over_count({"lines": [you("hello", end=120)]}))

    def test_stopped_call_uses_the_same_counters(self):
        call = {
            "lines": [
                you("Sounds fair, right?"),
                you("Don't you think the plan slipped?"),
                you("What changed? Who noticed?"),
                you("And what else?"),
                you("Why did it stall?"),
                them("one two three four", end=36 * 60),
            ],
            "planned_minutes": 30,
        }
        self.assertEqual(
            score.local_count('Leading questions and "right?"', call)[1],
            str(score.right_leading_count(call)),
        )
        self.assertEqual(
            score.local_count("Two questions at once", call)[1],
            str(score.two_question_count(call)),
        )
        self.assertEqual(
            score.local_count('"And what else?"', call)[1],
            str(score.and_what_else_count(call)),
        )
        self.assertEqual(
            score.local_count("Minutes over time", call)[1],
            str(score.minutes_over_count(call)),
        )
        self.assertEqual(
            score.local_count("Repeated why", call)[1],
            str(score.repeated_why_count(call)),
        )
        share = score.local_count("Noted: share of the words", call)
        self.assertEqual(share[1], f"{score.talk_share_percent(call)}%")
        self.assertFalse(score.local_count("Interruptions", call)[0])
        self.assertFalse(
            score.local_count("Talked over an answer they had just given", call)[0]
        )
        self.assertEqual(
            score.count_values(call)["talked_over"], score.talked_over_count(call)
        )


class StripTests(unittest.TestCase):
    def test_config_gate_is_empty_until_a_known_name_is_listed(self):
        call = {"lines": [you("What changed? Who noticed?")]}
        self.assertEqual(score.strip_items(call, None), [])
        self.assertEqual(score.strip_items(call, {}), [])
        self.assertEqual(score.strip_items(call, {"live_counts": []}), [])
        self.assertEqual(score.strip_items(call, {"live_counts": "two_questions"}), [])
        shown = score.strip_items(
            call, {"live_counts": ["nope", 4, "two_questions", "two_questions"]}
        )
        self.assertEqual([item["name"] for item in shown], ["two_questions"])

    def test_strip_text_target_and_one_colour_change(self):
        call = {
            "lines": [
                you("Sounds fair, right?"),
                you("Still open, right?"),
                you("Don't you think so?"),
                you("Isn't it late?"),
                you("Wouldn't you wait?"),
                you("What changed? Who noticed?"),
                you("And what else?"),
                you("Why did it stall?"),
                them("one two three four five six", 0, 8),
                you("I jumped in", 2, 4),
            ]
        }
        items = {
            item["name"]: item
            for item in score.strip_items(
                call, {"live_counts": list(score.COUNT_ORDER)}
            )
        }
        self.assertEqual(items["right_leading"]["text"], "Right 5 / 5")
        self.assertFalse(items["right_leading"]["off"])
        over = {"lines": call["lines"] + [you("Didn't you see it?")]}
        tipped = score.strip_items(over, {"live_counts": ["right_leading"]})[0]
        self.assertEqual(tipped["text"], "Right 6 / 5")
        self.assertTrue(tipped["off"])
        self.assertEqual(items["two_questions"]["text"], "Two questions 1 / 0")
        self.assertTrue(items["two_questions"]["off"])
        quiet = score.strip_items(
            {"lines": [you("What changed?")]}, {"live_counts": ["two_questions"]}
        )[0]
        self.assertEqual(quiet["text"], "Two questions 0 / 0")
        self.assertFalse(quiet["off"])
        self.assertEqual(items["and_what_else"]["text"], "And what else? 1 / 3+")
        self.assertTrue(items["and_what_else"]["off"])
        enough = {
            "lines": [
                you("And what else?"),
                you("And what else?"),
                you("And what else?"),
            ]
        }
        met = score.strip_items(enough, {"live_counts": ["and_what_else"]})[0]
        self.assertEqual(met["text"], "And what else? 3 / 3+")
        self.assertFalse(met["off"])
        self.assertEqual(items["repeated_why"]["text"], "Why 1 / 0")
        self.assertTrue(items["repeated_why"]["off"])
        self.assertEqual(items["talked_over"]["text"], "Talked over 1 / 0")
        self.assertTrue(items["talked_over"]["off"])
        self.assertFalse(items["talk_share"]["off"])
        self.assertNotIn("/", items["talk_share"]["text"])
        self.assertTrue(items["talk_share"]["text"].endswith("%"))
        self.assertNotIn("minutes_over", items)
        order = [
            item["name"]
            for item in score.strip_items(
                call, {"live_counts": ["talked_over", "two_questions"]}
            )
        ]
        self.assertEqual(order, ["talked_over", "two_questions"])

    def test_minutes_over_merges_into_the_timer_only_when_enabled(self):
        previous_session, previous_config = app.session, app.config
        session = app.Session()
        app.session = session
        app.config = {}
        try:
            session.state = "listening"
            session.planned_minutes = 60
            session.replay_clock = 20 * 60
            self.assertEqual(
                app.clock_view(), {"text": "20 min in · 40 min left", "warn": False}
            )
            app.config = {"live_counts": ["minutes_over"]}
            self.assertEqual(app.clock_view(), {"text": "20 of 60 min", "warn": False})
            session.replay_clock = 52 * 60
            self.assertEqual(app.clock_view(), {"text": "52 of 60 min", "warn": False})
            session.replay_clock = 61 * 60
            self.assertEqual(app.clock_view(), {"text": "61 of 60 min", "warn": True})
            self.assertEqual(app.live_count_view(), [])
            session.lines = [you("What changed? Who noticed?")]
            app.config = {"live_counts": ["two_questions", "minutes_over"]}
            shown = app.live_count_view()
            self.assertEqual(
                shown,
                [{"name": "two_questions", "text": "Two questions 1 / 0", "off": True}],
            )
            self.assertNotIn("live_counts", app.session.snapshot())
            self.assertNotIn("live_counts", app.session.record())
        finally:
            app.session = previous_session
            app.config = previous_config

    def test_strip_is_beside_the_reminders_and_wraps_without_noise(self):
        page = PAGE.read_text(encoding="utf-8")
        ask = page.index('id="asknext"')
        focus = page.index('id="focus-strip"')
        counts = page.index('id="live-counts"')
        self.assertLess(ask, focus)
        self.assertLess(focus, counts)
        self.assertLess(counts, page.index('id="tab-questions"'))
        block = page.split("#live-counts {", 1)[1].split("}", 1)[0]
        self.assertIn("flex-wrap: wrap", block)
        self.assertIn(
            "flex-wrap: wrap", page.split("#focus-strip {", 1)[1].split("}", 1)[0]
        )
        self.assertIn("#live-counts .meter.off { color: var(--warn);", page)
        self.assertIn("renderLiveCounts", page)
        self.assertNotIn("new Audio", page)
        self.assertNotIn("speechSynthesis", page)
        painter = page.split("function renderLiveCounts", 1)[1].split(
            "function renderFocus", 1
        )[0]
        self.assertNotIn("animation", painter)
        self.assertNotIn("alert(", painter)
        self.assertIn('item.off ? "meter off" : "meter"', painter)


class CheckScriptTests(unittest.TestCase):
    def test_script_prints_numbers_only(self):
        payload = {
            "lines": [
                you(f"Don't you think {SECRET} slipped, right?", 2, 4),
                you("What changed? Who noticed?"),
                you("And what else?"),
                you("Why did it stall?"),
                them(f"{SECRET} kept talking", 0, 8),
            ],
            "planned_minutes": 60,
        }
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            path = Path(folder) / "state.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(path)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(SECRET, result.stdout)
        self.assertNotIn(SECRET, result.stderr)
        lines = result.stdout.splitlines()
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r"^[a-z_]+ [0-9]+$")
        got = dict(item.split() for item in lines)
        self.assertEqual(got["right_leading"], "1")
        self.assertEqual(got["two_questions"], "1")
        self.assertEqual(got["and_what_else"], "1")
        self.assertEqual(got["repeated_why"], "1")
        self.assertEqual(got["minutes_over"], "0")
        self.assertEqual(got["talked_over"], "1")
        self.assertIn("talk_share", got)


if __name__ == "__main__":
    unittest.main()
