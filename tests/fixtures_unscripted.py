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
    return {
        "id": id_,
        "speaker": speaker,
        "text": text,
        "raw": text,
        "clock": "09:00:00",
        "start": float(id_),
        "end": float(id_) + 0.5,
        "cut": False,
        "segments": 1,
        "reviewed": True,
        "screened": True,
    }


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


def journey():
    """One invented call: a short aside, a skipped-ahead question, a re-ask after another question,
    a multi-line question answered on its first line, an answer volunteered before its question,
    an answer after the cap, and Closing held until the nudge."""
    lines = [
        turn(0, "You", "Can you see my screen?"),
        turn(1, "Them", "Twelve staff joined this year from the new office."),
        turn(2, "You", "Where should the next workshop be held this spring?"),
        turn(3, "You", "Who owns the weekly plan for the whole team?"),
        turn(4, "You", "What did the launch change for the team this quarter?"),
        turn(
            5, "Them", "The launch moved the core product and the team noticed first."
        ),
        turn(6, "You", "Who owns the weekly plan once that window has closed?"),
        turn(7, "You", "How many staff joined this year from the new office?"),
        turn(
            8, "You", "What budget was set for the launch and what was actually spent?"
        ),
        turn(9, "You", "Who should we hire for the new team?"),
    ]
    for n in range(10, 80):
        lines.append(turn(n, "Them", f"Unrelated note {n} about the weather."))
    lines.append(turn(80, "Them", "The hiring plan is one engineer for the new team."))
    return lines
