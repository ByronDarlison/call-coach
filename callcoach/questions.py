"""Read a Markdown questions file and write the end-of-call results."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from .review import answer_review

LIST_ITEM = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")
HEADING = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
MAX_FILE_BYTES = 256 * 1024
MAX_QUESTIONS = 300
MAX_QUESTION_CHARS = 600
MAX_NOTE_CHARS = 2000  # per question: the notes and opening lines together
MAX_PLANNED_MINUTES = 8 * 60
MAX_TERMS = 40
MAX_TERM_CHARS = 80
LENGTH_LINE = re.compile(
    r"^(?:planned\s+)?length:\s*(\d+)\s*(?:minutes?|mins?|min)?\s*$",
    re.IGNORECASE,
)
REMINDER_LINE = re.compile(r"^reminder:\s*(.*?)\s*$", re.IGNORECASE)
MAX_REMINDERS = 3
MAX_REMINDER_CHARS = 160


def plain(text: str) -> str:
    """Reminder text with control characters removed and surrounding space trimmed."""
    return "".join(
        ch for ch in text if unicodedata.category(ch) not in {"Cc", "Cf"}
    ).strip()


@dataclass
class Item:
    """Shared fields for questions and follow-ups.

    status: "open", "answered", "skipped" or "deferred". Who decided is in decided_by ("jev", "jev at stop", "jev, answered elsewhere", "you", "ai");
    manual means a person or the AI decided, and Jev leaves the item alone until it is set back to automatic.
    """

    text: str
    status: str = "open"
    manual: bool = False
    asked: bool = False  # the interviewer was heard asking it
    asked_line: int | None = None  # id of the transcript line where it was asked
    stretch_end: int | None = (
        None  # id of the line where the interviewer moved on to another question
    )
    answered_score: float = 0.0
    best_score: float = 0.0
    fit_score: float = 0.0
    high_passes: int = 0
    evidence_rev: str = ""  # the evidence last counted towards high_passes (a record; counted_revs decides)
    counted_revs: list[str] = field(
        default_factory=list
    )  # every evidence counted towards high_passes, once each
    scored_rev: str = ""  # the evidence last fully scored, for the record (app's cache decides what is sent again)
    early_line: int | None = (
        None  # first line of earlier talk that already looked like an answer
    )
    decision_lines: list[int] = field(
        default_factory=list
    )  # the lines Jev's tick rested on
    pass_lines: list[list[int]] = field(
        default_factory=list
    )  # the lines behind each counted pass
    decided_by: str | None = None
    decided_at: str | None = None
    decision_score: float | None = None
    skip_reason: str | None = None
    plan_review: dict | None = None
    review_after: int | None = (
        None  # superseded evidence before this turn cannot tick it again
    )
    partial_at_stop: bool = False
    windows: list = field(
        default_factory=list
    )  # per ask: [start, end or None]; recomputed, never trusted from a file
    early_answer: bool = (
        False  # evidence outside this question's own windows; never ticks by itself
    )
    not_checked: bool = False  # a closed check returned nothing usable
    raw_best: float | None = (
        None  # highest answered or part value returned, scope gate or not
    )
    scope_best: float | None = None  # highest scope value returned
    decision_window: int | None = None  # window index of the last counted pass
    decision_rev: str | None = None  # revision of that pass; never printed
    decision_scope: float | None = None
    decision_part0: float | None = None  # None on a single-line question
    decision_support: list = field(
        default_factory=list
    )  # ids of the scoring events this tick rests on

    if TYPE_CHECKING:
        # The concrete Question and Followup subclasses provide this property.
        @property
        def key(self) -> str: ...

    def __post_init__(self) -> None:
        """Offer bookkeeping stays off the saved record. Fresh items and old saves start from the same defaults."""
        if not hasattr(self, "late_answer"):
            self.late_answer = False
        if not hasattr(self, "reopens"):
            self.reopens = 0
        if not hasattr(self, "scope_blocked_revs"):
            self.scope_blocked_revs: dict[int, list[str]] = {}
        if not hasattr(self, "window_revs"):
            self.window_revs: dict[int, list[str]] = {}

    @property
    def answered(self) -> bool:
        return self.status == "answered"

    @property
    def skipped(self) -> bool:
        return self.status == "skipped"

    @property
    def partial(self) -> bool:
        """Asked, not ticked, but Jev saw part of an answer."""
        return self.status == "open" and (
            self.partial_at_stop or (self.asked and self.best_score >= 0.3)
        )

    def decide(
        self,
        status: str,
        by: str,
        score: float | None = None,
        reason: str | None = None,
    ) -> None:
        self.status, self.decided_by, self.decision_score = status, by, score
        self.decided_at = datetime.now().strftime("%H:%M:%S")
        self.skip_reason = reason if status == "skipped" else None
        self.manual = by in ("you", "ai")
        self.partial_at_stop = False
        self.early_answer = False
        self.late_answer = False
        self.not_checked = False

    def record(self) -> dict:
        out = asdict(self)
        out.pop("followups", None)
        out["key"] = self.key
        return out


@dataclass
class Question(Item):
    number: int = 0
    section: str | None = None
    followups: list[Followup] = field(default_factory=list)
    parts: list[str] = field(
        default_factory=list
    )  # the question, then each indented line, for display only
    notes: list[str] = field(
        default_factory=list
    )  # indented code block under it: shown to you, never scored
    intro: list[str] = field(
        default_factory=list
    )  # plain lines just before it: what to say first
    # For a question with several lines (parts), each line is scored on its own:
    part_best: list[float] = field(default_factory=list)  # best score per line
    part_hits: list[int] = field(
        default_factory=list
    )  # passes over the bar per line, on different evidence
    part_revs: list[str] = field(
        default_factory=list
    )  # the evidence last counted per line (a record)
    part_counted: list[list[str]] = field(
        default_factory=list
    )  # per line: every evidence counted, once each
    part_covered: list[int] | None = (
        None  # exact part indices, unavailable in older saves
    )
    parts_answered: int = 0  # lines that count as answered
    part_lines: list[list[int]] = field(
        default_factory=list
    )  # per line: transcript ids its scores over the bar came from

    def clear_parts(self) -> None:
        """Forget every line score (a correction or a hand-back to Jev): they rest on old evidence."""
        (
            self.part_best,
            self.part_hits,
            self.part_revs,
            self.part_lines,
            self.parts_answered,
        ) = [], [], [], [], 0
        self.part_counted, self.part_covered = [], None

    def parts_state(self) -> list:
        """None before the question is asked; covered or not covered after, one entry per line."""
        total = self.parts_total
        if not total:
            return []
        if not self.asked:
            return [None] * total
        covered = set(self.part_covered or [])
        return ["covered" if n in covered else "not covered" for n in range(total)]

    @property
    def parts_total(self) -> int:
        lines = [
            p for p in self.parts if p.strip()
        ]  # the same rule as jev.scored_parts
        return len(lines) if len(lines) > 1 else 0

    @property
    def partial(self) -> bool:
        """Open, and either some of its lines answered, or asked with part of an answer seen (in the whole
        question or in one of its lines)."""
        return self.status == "open" and (
            super().partial
            or self.parts_answered > 0
            or (self.asked and max(self.part_best, default=0.0) >= 0.3)
        )

    def guide(self) -> dict:
        """The display-only fields, which a reset must keep."""
        return {
            "parts": list(self.parts),
            "notes": list(self.notes),
            "intro": list(self.intro),
        }

    @property
    def key(self) -> str:
        return str(self.number)


@dataclass
class Followup(Item):
    key_: str = (
        ""  # "4.1" = first follow-up under question 4; "f1" = first question on its own
    )
    source: str = "ai"  # "ai" (over MCP) or "live" (heard on the call)
    asked_live: bool = False  # asked during the call without being on the list
    from_line: int | None = None  # the flagged answer this follow-up digs into

    @property
    def key(self) -> str:
        return self.key_

    @property
    def parent_number(self) -> int | None:
        return int(self.key_.split(".")[0]) if "." in self.key_ else None


@dataclass
class Questions:
    title: str
    questions: list[Question]
    planned_minutes: int | None = (
        None  # optional Length line: the call's planned length, never a question
    )
    terms: list[str] = field(
        default_factory=list
    )  # ## Terms: names and terms, never questions
    reminders: list[str] = field(
        default_factory=list
    )  # Reminder lines before the first question, never questions


def parse_questions(markdown: str, fallback_title: str = "Questions") -> Questions:
    """Every top-level list item is a question; ## headings group them; a single # heading is the title.
    Indented list items and indented lines under a question are added to that question's text.
    An indented ``` code block under a question holds notes for you: shown with the question when it is next,
    never sent to Jev and never scored. Plain unindented lines just before a question (after its heading) are
    shown above it, for example what to say first. Any other ``` code block is ignored.
    A `Length: 60 minutes` line before the first question sets the planned length. It is not a question,
    a section, or an opening line. Without it, planned_minutes stays empty.
    A `Reminder:` line in that same zone sets a reminder for this call. Up to three. They are not
    questions and not opening lines. A fourth line, an empty line, or a line over 160 characters is an
    error that does not include the line's text. A `Reminder:` line after a question is left as it is.
    A `## Terms` section lists names and terms. Its lines are never questions, never a section in the
    list, and never scored."""
    questions: list[Question] = []
    title, section, in_fence, fence_owner = None, None, False, None
    intro: list[str] = []
    planned: int | None = None
    terms: list[str] = []
    reminders: list[str] = []
    in_terms = False
    for line in markdown.splitlines():
        fence = FENCE.match(line)
        if fence:
            if in_terms:
                in_fence = not in_fence
                continue
            if in_fence:
                in_fence, fence_owner = False, None
            else:
                in_fence = True
                indented = line[:1].isspace()
                fence_owner = (
                    questions[-1] if indented and questions and not intro else None
                )
            continue
        if in_fence:
            if in_terms:
                continue
            note = re.sub(r"^\s*(?:[-*+]\s+)?", "", line).strip()
            if fence_owner is not None and note:
                fence_owner.notes.append(note)
            continue
        heading = HEADING.match(line)
        if heading:
            if heading.group(2).casefold() == "terms" and len(heading.group(1)) >= 2:
                in_terms = True
                intro = []
                continue
            in_terms = False
            if len(heading.group(1)) == 1 and title is None and not questions:
                title = heading.group(2)
            else:
                section = heading.group(2)
            intro = []
            continue
        if in_terms:
            term = line.strip()
            if not term:
                continue
            item = LIST_ITEM.match(line)
            term = (item.group(2) if item else term).strip()
            if not term:
                continue
            if len(term) > MAX_TERM_CHARS:
                raise ValueError(f"A term is longer than {MAX_TERM_CHARS} characters.")
            terms.append(term)
            if len(terms) > MAX_TERMS:
                raise ValueError(f"More than {MAX_TERMS} terms.")
            continue
        if not questions:
            length = LENGTH_LINE.match(line.strip())
            if length:
                minutes = int(length.group(1))
                if planned is not None:
                    raise ValueError("The planned length is set more than once.")
                if not 1 <= minutes <= MAX_PLANNED_MINUTES:
                    raise ValueError(
                        f"The planned length must be between 1 and {MAX_PLANNED_MINUTES} minutes."
                    )
                planned = minutes
                intro = []
                continue
            reminder = REMINDER_LINE.match(line.strip())
            if reminder:
                text = plain(reminder.group(1))
                if not text:
                    raise ValueError("A reminder line is empty.")
                if len(text) > MAX_REMINDER_CHARS:
                    raise ValueError(
                        f"A reminder is longer than {MAX_REMINDER_CHARS} characters."
                    )
                reminders.append(text)
                if len(reminders) > MAX_REMINDERS:
                    raise ValueError(f"More than {MAX_REMINDERS} reminders.")
                continue
        item = LIST_ITEM.match(line)
        if item and not item.group(1):
            text = item.group(2)
            questions.append(
                Question(
                    text=text,
                    number=len(questions) + 1,
                    section=section,
                    parts=[text],
                    intro=intro,
                )
            )
            intro = []
        elif questions and line.strip() and (item or line[:1].isspace()):
            intro = []  # a plain line followed by more of the question was not an opening line
            extra = item.group(2) if item else line.strip()
            questions[-1].text += ("; " if item else " ") + extra
            if item:
                questions[-1].parts.append(extra)
            else:
                questions[-1].parts[-1] += " " + extra
        elif line.strip() and not line[:1].isspace():
            intro.append(line.strip())
    for q in questions:
        if len(q.text) > MAX_QUESTION_CHARS:
            raise ValueError(
                f"Question {q.number} is longer than {MAX_QUESTION_CHARS} characters."
            )
        if sum(len(n) for n in q.notes + q.intro) > MAX_NOTE_CHARS:
            raise ValueError(
                f"The notes for question {q.number} are longer than {MAX_NOTE_CHARS} characters."
            )
    if not questions:
        raise ValueError(
            "No questions found: write each question as a list item (- or 1.)."
        )
    if len(questions) > MAX_QUESTIONS:
        raise ValueError(f"More than {MAX_QUESTIONS} questions.")
    return Questions(
        title=title or fallback_title,
        questions=questions,
        planned_minutes=planned,
        terms=terms,
        reminders=reminders,
    )


def _mark(item: Item) -> str:
    return "x" if item.answered else " "


def _note(item: Item) -> str:
    if item.status == "deferred":
        return " *(deferred)*"
    if item.skipped:
        return (
            " *(skipped" + (f": {item.skip_reason}" if item.skip_reason else "") + ")*"
        )
    if item.answered and item.decided_by:
        return f" *(ticked by {item.decided_by})*"
    if item.partial:
        done, total = (
            getattr(item, "parts_answered", 0),
            getattr(item, "parts_total", 0),
        )
        return (
            f" *(partly answered: {done} of {total} lines)*"
            if done and total
            else " *(partly answered)*"
        )
    if item.asked:
        return " *(asked, not answered)*"
    return ""


def render_results(
    title: str,
    started: datetime,
    questions: list[Question],
    loose: list[Followup],
    usage: dict | None = None,
    transcript: list[dict] | None = None,
) -> str:
    lines = [
        f"# {title}: results",
        "",
        f"Call started {started.strftime('%d-%b-%Y %H:%M')}.",
    ]
    if usage:
        complete = usage.get("cost_complete", True)
        lines.append(
            f"Jev: {usage['requests']} requests, {usage['input_tokens']:,} input tokens, "
            + (
                f"about US${usage['estimated_cost_usd']:.3f}."
                if complete
                else f"at least US${usage['estimated_cost_usd']:.3f} (some replies had no usage receipt)."
            )
        )
    lines.append("")

    def append_review(item: Item, indent: str = "    ") -> None:
        review = answer_review(item, transcript or [])
        for turn in review["evidence"]:
            excerpt = re.sub(
                r"([\\`*_[\]<>~|:])", r"\\\1", " ".join(turn["text"].split())
            )
            lines.append(f"{indent}- Scoring evidence ({turn['clock']}): {excerpt}")
        for part in review["missing"]:
            lines.append(f"{indent}- Needs confirmation: {part}")
        if item.plan_review:
            lines.append(
                f"{indent}- Plan review: {item.plan_review['action']} ({item.plan_review['clock']})"
            )

    gaps = [line for line in transcript or [] if line.get("gap")]
    if gaps:
        lines.extend(["## Recording interruptions", ""])
        lines.extend(f"- ({line['clock']}) {line['text']}" for line in gaps)
        lines.append("")

    section = None
    for q in questions:
        if q.section and q.section != section:
            section = q.section
            if lines[-1]:
                lines.append("")
            lines += [f"## {section}", ""]
        lines.append(f"- [{_mark(q)}] {q.text}{_note(q)}")
        append_review(q)
        for f in q.followups:
            lines.append(f"    - [{_mark(f)}] {f.text} *(follow-up)*{_note(f)}")
            append_review(f, "        ")
    if loose:
        lines += ["", "## Other questions", ""]
        for f in loose:
            tag = " *(asked off-list)*" if f.asked_live else ""
            lines.append(f"- [{_mark(f)}] {f.text}{tag}{_note(f)}")
            append_review(f)
    return "\n".join(lines).strip() + "\n"


def render_transcript(title: str, started: datetime, lines_: list[dict]) -> str:
    out = [
        f"# {title}: transcript",
        "",
        f"Call started {started.strftime('%d-%b-%Y %H:%M')}.",
        "",
    ]
    for line in lines_:
        if line.get("gap"):
            out.append(f"({line['clock']}) {line['text']}")
        else:
            out.append(f"**{line['speaker']}** ({line['clock']}): {line['text']}")
        for edit in line.get("date_reviews", []):
            out.append(
                f"    Date {edit['action']} by {edit['source']}: {edit['original']} → {edit['replacement']}"
            )
        out.append("")
    return "\n".join(out).strip() + "\n"
