"""## Terms: names and terms reach transcription and scoring, and are never questions."""

import json
import unittest
from pathlib import Path

from callcoach.audio import Pipeline
from callcoach.jev import JevClient, thresholds
from callcoach.questions import parse_questions

FILE = """
## Terms
- Northwind
Ada Quinn

## Work
1. What would make next quarter a win?
   - and who owns it?

## Terms
- What is your name?
"""


class TermsParseTests(unittest.TestCase):
    def test_terms_are_never_questions_sections_or_scored_text(self):
        parsed = parse_questions(FILE)
        self.assertEqual(parsed.terms, ["Northwind", "Ada Quinn", "What is your name?"])
        self.assertEqual([q.section for q in parsed.questions], ["Work"])
        self.assertEqual(
            parsed.questions[0].text,
            "What would make next quarter a win?; and who owns it?",
        )
        sent = json.dumps(JevClient._score_questions(parsed.questions[0], True))
        self.assertNotIn("Northwind", sent)
        self.assertNotIn("Ada Quinn", sent)
        self.assertNotIn("What is your name?", sent)
        readme = Path(__file__).resolve().parents[1].joinpath("README.md").read_text()
        self.assertIn("## Terms", readme)
        self.assertIn("never scored", readme)

    def test_terms_after_the_last_questions_do_not_become_the_last_section(self):
        parsed = parse_questions(
            "## Closing\n1. What will you do?\n## Terms\n- Northwind\n"
        )
        self.assertEqual(parsed.questions[0].section, "Closing")
        self.assertEqual(parsed.terms, ["Northwind"])


class TermsRequestTests(unittest.IsolatedAsyncioTestCase):
    def jev(self):
        jev = object.__new__(JevClient)
        jev.model = "jev-latest"
        jev.limits = thresholds()
        return jev

    def test_the_interviewer_request_carries_terms_as_context_not_as_a_question(self):
        parsed = parse_questions(FILE)
        jev = self.jev()
        body = jev._interviewer_body(
            "What would make next quarter a win?",
            [],
            parsed.questions,
            {},
            parsed.terms,
        )
        self.assertIn("Northwind", body["state"])
        self.assertIn("Ada Quinn", body["state"])
        self.assertNotIn("Northwind", json.dumps(body["questions"]))
        bare = jev._interviewer_body(
            "What would make next quarter a win?", [], parsed.questions, {}, None
        )
        self.assertNotIn("Names and terms", bare["state"])

    async def test_the_score_request_carries_terms_as_context_not_as_a_question(self):
        parsed = parse_questions(FILE)
        jev = self.jev()
        seen = {}

        async def fake_ask(purpose, state, questions):
            seen["state"] = state
            seen["questions"] = questions
            return {}

        jev._ask = fake_ask
        line = {"id": 1, "speaker": "Them", "text": "A full book of work."}
        await jev.score([line], parsed.questions, with_fit=False, terms=parsed.terms)
        self.assertIn("Northwind", seen["state"])
        self.assertNotIn("Northwind", json.dumps(seen["questions"]))


class WhisperPromptTests(unittest.TestCase):
    def pipeline(self, prompt):
        return Pipeline(
            Path("/nonexistent"),
            Path("/nonexistent"),
            lambda _segment: None,
            lambda *_args: None,
            whisper_port=9,
            prompt=prompt,
        )

    def test_the_whisper_command_uses_the_initial_prompt_for_a_terms_list(self):
        command = self.pipeline("Northwind, Ada Quinn").whisper_command(
            "whisper-server"
        )
        self.assertEqual(command[command.index("--prompt") + 1], "Northwind, Ada Quinn")
        self.assertIn("--carry-initial-prompt", command)
        self.assertNotIn("-p", command)
        self.assertNotIn(
            "--prompt", self.pipeline(None).whisper_command("whisper-server")
        )


if __name__ == "__main__":
    unittest.main()
