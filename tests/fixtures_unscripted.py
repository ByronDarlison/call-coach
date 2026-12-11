"""Invented questions and turns for the unscripted-call tests. No real call wording."""

from callcoach import app
from callcoach.jev import thresholds
from callcoach.questions import parse_questions

LIST = """# Invented checklist

Length: 45

## Opening

1. Who owns the weekly plan?
2. What did the launch change for the team?
   - Which product moved
   - Who noticed first
3. How many staff joined this year?

## Middle

4. Where should the next workshop be held?
5. What will the budget cover next quarter?
   - Which line grew
   - What stays fixed
6. When will the hiring plan be ready?

## Closing

7. What should we revisit next month?
8. Who will send the notes?
"""


def turn(id_, speaker, text):
    return {"id": id_, "speaker": speaker, "text": text, "raw": text, "clock": "09:00:00",
            "start": float(id_), "end": float(id_) + 0.5, "cut": False, "segments": 1,
            "reviewed": True, "screened": True}


def session(planned=45):
    parsed = parse_questions(LIST)
    app.session = s = app.Session()
    s.questions = parsed.questions
    s.planned_minutes = planned if planned is not None else parsed.planned_minutes
    s.questions_path = "invented.md"
    s.call_id = "invented"
    s.state = "listening"
    app.limits.clear()
    app.limits.update(thresholds())
    app.clear_scores()
    app.jev = None
    return s


def fill(s, last):
    s.lines = [turn(i, "Them", f"Turn {i} about the plan.") for i in range(last + 1)]
    return s
