"""Local, conservative review suggestions. Suggestions never decide an item or edit a turn."""
from __future__ import annotations

import calendar
import re
from datetime import date

MONTHS = {name.lower(): n for n, name in enumerate(calendar.month_name) if name}
MONTHS.update({name.lower(): n for n, name in enumerate(calendar.month_abbr) if name})
MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
WEEKDAY = "|".join(calendar.day_name)
DAY = r"\d{1,2}(?:st|nd|rd|th)?"
DATE = re.compile(
    rf"\b(?:(?P<weekday>{WEEKDAY})(?:,\s*|\s+))?"
    rf"(?:(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})|(?P<month>{MONTH})\.?\s+(?P<day>{DAY})"
    rf"|(?P<reverse_day>{DAY})\s+(?:of\s+)?(?P<reverse_month>{MONTH})\.?)"
    rf"(?:,?\s+(?P<year>\d{{4}}))?\b", re.I)
PLAN = re.compile(
    r"^\s*(?:(?:okay|yes)[, ]+)?(?:(?:let['’]s|(?:we|I)(?: (?:will|agreed to|decided to))?)\s+)?"
    r"(?:cancel(?:led|ed)?|postpone(?:d)?|defer(?:red)?|reschedule(?:d)?|move(?:d)?)\s+"
    r"(?:the |our )?(?P<event>[^.!?;]{3,100})", re.I)
STOP = frozenset("a an at by do for from has is it of on our the their to us we was were will with you your "
                 "who what when where how should can could please this that be and or next confirmed".split())
PREP = re.compile(r"\b(attend\w*|invite\w*|agenda|prepar\w*|survey|questionnaire|read\w*|material\w*)\b", re.I)


def terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{2,}", text.lower())) - STOP


def date_value(match: re.Match, year: int) -> date | None:
    try:
        if match["iso"]:
            return date.fromisoformat(match["iso"])
        month = MONTHS[(match["month"] or match["reverse_month"]).lower()]
        day = int(re.match(r"\d+", match["day"] or match["reverse_day"])[0])
        return date(int(match["year"] or year), month, day)
    except ValueError:
        return None


def turn_view(line: dict) -> dict:
    return {key: line[key] for key in ("id", "clock", "text")}


def date_reviews(lines: list[dict], year: int) -> list[dict]:
    """Compare explicit dates only when their surrounding event wording matches."""
    seen = {}
    flags = []
    for line in lines:
        text = line["text"]
        matches = list(DATE.finditer(text))
        for match in matches:
            value = date_value(match, year)
            subject = frozenset(terms(text[:match.start()] + " " + text[match.end():]))
            previous = seen.get(subject) if len(matches) == 1 and len(subject) >= 2 else None
            reason = None
            other = None
            reference_ids = [line["id"]]
            if value is None:
                reason = "Invalid calendar date"
            elif match["weekday"] and value.strftime("%A").lower() != match["weekday"].lower():
                reason = "Weekday and date disagree"
            elif previous and previous[0] != value:
                reason = "Two dates for the same wording"
                other = turn_view(previous[1])
                reference_ids.insert(0, previous[1]["id"])
            if reason and not any(edit["start"] == match.start() and edit["replacement"] == match[0]
                                  and edit["line_text"] == text for edit in line.get("date_reviews", [])):
                flags.append({"line": turn_view(line), "other": other, "start": match.start(), "heard": match[0],
                              "reason": reason, "reference_ids": reference_ids})
            if value and len(matches) == 1 and len(subject) >= 2:
                seen[subject] = value, line
    return flags


def plan_review(item, lines: list[dict], year: int | None = None) -> dict | None:
    if item.status != "open" or item.manual or not PREP.search(item.text):
        return None
    question = terms(item.text)
    for line in reversed(lines):
        text = line["text"].strip()
        if "?" in text or re.search(r"\b(if|might|maybe|could|consider|tentative|possibly|should)\b", text, re.I):
            continue
        match = PLAN.match(text)
        if not match:
            continue
        # Match a named event, not a generic reference like “the meeting”.
        event_text = re.split(r"\s+(?:until|from|to|because|instead|and)\s+", match["event"], maxsplit=1)[0]
        event = terms(DATE.sub("", event_text)) - {"date", "meeting", "session", "event", "call", "appointment"}
        event_dates = {date_value(m, year) for m in DATE.finditer(event_text)} if year else set()
        question_dates = {date_value(m, year) for m in DATE.finditer(item.text)} if year else set()
        event_dates.discard(None)
        question_dates.discard(None)
        if ((event and event <= question) or (not event and event_dates & question_dates)) and (
                not event_dates or not question_dates or event_dates & question_dates):
            if item.plan_review and item.plan_review["line"] == line["id"] and item.plan_review["text"] == line["text"]:
                return None
            return turn_view(line)
    return None


def answer_review(item, lines: list[dict]) -> dict:
    evidence = []
    missing = []
    if item.answered and not item.manual:
        ids = set(item.decision_lines)
        candidates = [line for line in lines if line["id"] in ids and line["speaker"] == "Them"
                      and line.get("screened") and not line.get("suspect") and not line.get("failed")]
        evidence = [{**turn_view(line), "text": line["text"][:240] + ("…" if len(line["text"]) > 240 else "")}
                    for line in candidates[-3:]]
    if (item.answered or item.partial) and not item.manual and getattr(item, "part_best", []):
        covered = item.part_covered
        parts = [part for part in item.parts if part.strip()]
        if covered is None:  # older records only distinguish parts that never passed the bar
            covered = [index for index, hits in enumerate(item.part_hits) if hits]
        missing = [part for index, part in enumerate(parts) if index not in covered]
    return {"evidence": evidence, "missing": missing}
