"""call-coach#14: on a long call the end-of-call pass must run even when re-checking earlier automatic ticks
takes all the time it is given. All text here is made up."""

import asyncio
import unittest

from callcoach import app

from .test_core import FakeJev, line
from .test_scoring_cache import session


class SlowRecheck(FakeJev):
    """Re-checking a tick never finishes in time; at Stop, question 3 is answered on line 3."""

    async def contradiction(self, item, accepted, later):
        await asyncio.sleep(30)
        return {"score": 0.0, "line_id": None}

    async def score(self, lines, items, **k):
        hit = 0.99 if 3 in [l["id"] for l in lines] else 0.1
        return {i.key: (hit if i.key == "3" else 0.1, None) for i in items}


class LongCallStopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        app.jev = None

    async def test_the_end_of_call_pass_runs_after_a_slow_recheck(self):
        s = session()
        s.lines = [line(0, "You", "Who decides who goes, you or your team leaders?"),
                   line(1, "Them", "I decide, every single time."),
                   line(2, "You", "Who should be in the room for the planning day?"),
                   line(3, "Them", "The two shift leads and the bookkeeper.")]
        app.mark_asked("1", s.lines[0])
        app.mark_asked("3", s.lines[2])
        q1 = s.questions[0]
        q1.decide("answered", "jev", 0.9)
        q1.decision_lines = [0, 1]  # an automatic tick with later speech: it gets re-checked at Stop
        app.jev = SlowRecheck()
        problem = await app.final_scores(timeout=0.6)
        self.assertTrue(s.questions[2].answered)  # before the fix: the pass never ran, question 3 stayed open
        self.assertIn("contradiction check", problem)


if __name__ == "__main__":
    unittest.main()
