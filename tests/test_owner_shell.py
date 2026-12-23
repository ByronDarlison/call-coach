"""The owner page uses the approved calm shell. Checks the page source only."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "callcoach" / "static" / "index.html"


class OwnerShellTests(unittest.TestCase):
    def setUp(self):
        self.page = PAGE.read_text(encoding="utf-8")

    def test_page_renders_with_text_content_only(self):
        self.assertNotIn("innerHTML", self.page)
        self.assertNotIn("insertAdjacentHTML", self.page)
        self.assertNotIn("outerHTML", self.page)
        self.assertIn("textContent", self.page)

    def test_ask_next_has_no_pulse_or_flash_animation(self):
        for banned in (
            "@keyframes pulse",
            "@keyframes flash",
            "@keyframes toast",
            "animation: pulse",
            "animation: flash",
            "animation: toast",
            "asknext.pulse",
            "li.new",
        ):
            self.assertNotIn(banned, self.page)

    def test_focus_region_sits_under_ask_next(self):
        ask = self.page.index('id="asknext"')
        still_open = self.page.index('id="onnow"')
        focus = self.page.index('id="focus-strip"')
        self.assertLess(ask, still_open)
        self.assertLess(still_open, focus)
        self.assertIn('aria-label="Focus for this call"', self.page)
        self.assertIn('id="asknext-text"', self.page)
        self.assertNotIn(">History<", self.page)
        self.assertNotIn('class="counts"', self.page)

    def test_narrow_width_has_two_tabs_for_questions_and_transcript(self):
        self.assertRegex(self.page, r'id="tab-questions"[^>]*>Questions</button>')
        self.assertRegex(self.page, r'id="tab-transcript"[^>]*>Transcript</button>')
        narrow = self.page.split("@media (max-width: 760px)", 1)[1].split("@media", 1)[
            0
        ]
        self.assertIn(".ptabs { display: flex;", narrow)
        self.assertIn("body.pane-transcript #question-pane", narrow)
        self.assertIn("body:not(.pane-transcript) #transcript-pane", narrow)

    def test_setup_card_is_open_when_the_call_is_not_live(self):
        self.assertIn('<details id="call-setup" open>', self.page)
        place = self.page.split("function placeSetup(live)", 1)[1].split(
            "function renderHeader", 1
        )[0]
        self.assertIn("if (!live) setup.open = true;", place)
