"""A recheck that uses the whole Stop budget is a named timeout. All text here is made up."""

import asyncio
import unittest

from callcoach import app

from .test_core import FakeJev, line
from .test_scoring_cache import session


class SlowRecheck(FakeJev):
    """Re-checking a tick never finishes inside the Stop budget."""

    async def contradiction(self, item, accepted, later):
        await asyncio.sleep(30)
        return {"score": 0.0, "line_id": None}

    async def score(self, lines, items, **k):
        hit = 0.99 if 3 in [l["id"] for l in lines] else 0.1
        return {i.key: (hit if i.key == "3" else 0.1, None) for i in items}


class LongCallStopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        app.jev = None

    async def test_a_recheck_past_the_budget_is_named_timed_out(self):
        s = session()
        s.lines = [
            line(0, "You", "Who decides who goes, you or your team leaders?"),
            line(1, "Them", "I decide, every single time."),
            line(2, "You", "Who should be in the room for the planning day?"),
            line(3, "Them", "The two shift leads and the bookkeeper."),
        ]
        app.mark_asked("1", s.lines[0])
        app.mark_asked("3", s.lines[2])
        q1 = s.questions[0]
        q1.decide("answered", "jev", 0.9)
        q1.decision_lines = [
            0,
            1,
        ]  # an automatic tick with later speech: it gets re-checked at Stop
        app.jev = SlowRecheck()
        problem = await app.final_scores(timeout=0.6)
        self.assertEqual(s.stop_pass, "timed out")
        self.assertIn("timed out", problem)
        self.assertFalse(s.questions[2].answered)


if __name__ == "__main__":
    unittest.main()
