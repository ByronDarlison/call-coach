"""Local, conservative review suggestions. Suggestions never decide an item or edit a turn."""

from __future__ import annotations

import calendar
import re
from datetime import date
from typing import cast

MONTHS = {name.lower(): n for n, name in enumerate(calendar.month_name) if name}
MONTHS.update({name.lower(): n for n, name in enumerate(calendar.month_abbr) if name})
MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
WEEKDAY = "|".join(calendar.day_name)
DAY = r"\d{1,2}(?:st|nd|rd|th)?"
DATE = re.compile(
    rf"\b(?:(?P<weekday>{WEEKDAY})(?:,\s*|\s+))?"
    rf"(?:(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})|(?P<month>{MONTH})\.?\s+(?P<day>{DAY})"
    rf"|(?P<reverse_day>{DAY})\s+(?:of\s+)?(?P<reverse_month>{MONTH})\.?)"
    rf"(?:,?\s+(?P<year>\d{{4}}))?\b",
    re.IGNORECASE,
)
PLAN = re.compile(
    r"^\s*(?:(?:okay|yes|all right)[, ]+)?(?:so[, ]+)?(?:(?:let['’]s|(?:we|I)(?: (?:will|agreed to|decided to))?)\s+)?"
    r"(?:cancel(?:led|ed)?|postpone(?:d)?|defer(?:red)?|reschedule(?:d)?|move(?:d)?)\s+"
    r"(?:the |our )?(?P<event>[^!?;]{3,100})(?P<end>[!?;]?)",
    re.IGNORECASE,
)
STOP = frozenset(
    [
        "a",
        "an",
        "at",
        "by",
        "do",
        "for",
        "from",
        "has",
        "is",
        "it",
        "of",
        "on",
        "our",
        "the",
        "their",
        "to",
        "us",
        "we",
        "was",
        "were",
        "will",
        "with",
        "you",
        "your",
        "who",
        "what",
        "when",
        "where",
        "how",
        "should",
        "can",
        "could",
        "please",
        "this",
        "that",
        "be",
        "and",
        "or",
        "next",
        "confirmed",
    ]
)
PREP = re.compile(
    r"\b(attend\w*|invite\w*|agenda|prepar\w*|survey|questionnaire|read\w*|material\w*)\b",
    re.IGNORECASE,
)
ORDINAL = re.compile(r"(?:[1-9]|[12]\d|3[01])(?:st|nd|rd|th)", re.IGNORECASE)
TENTATIVE = re.compile(
    r"\b(if|might|maybe|could|consider|tentative|possibly|should|unless)\b",
    re.IGNORECASE,
)
CONVERSATION_COUNT = re.compile(
    r"\b(?:how many\b[^?.;]{0,100}\b(?:spok(?:e|en) (?:to|with)|speak (?:to|with)|"
    r"talk(?:ed)? (?:to|with)|chatt?ed with|met with|conversations?|(?:completed|held) (?:calls|meetings)|"
    r"(?:calls|meetings) (?:did you (?:complete|hold|have)|have you had|(?:were )?(?:completed|held)))|"
    r"(?:number|count) of (?:actual |completed )?(?:(?:customer|client|prospect) )?conversations?)\b",
    re.IGNORECASE,
)
UNITS = r"one|two|three|four|five|six|seven|eight|nine"
NUMBER_WORD = (
    rf"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[- ](?:{UNITS}))?|"
    rf"ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|{UNITS})"
)
QUANTITY = (
    rf"(?:[0-9]+(?:[.,][0-9]+)*|{NUMBER_WORD}(?: (?:hundred|thousand|million))?|"
    r"zero|none|no one|a dozen|a couple|a few|several)"
)
COMPLETED_CONVERSATION = re.compile(
    rf"\b(?:i|we)(?:(?: have| had|['’]ve)? |[^.!?;]{{0,80}}(?:,\s*(?:and\s+)?|\band\s+))"
    rf"(?:actually )?(?:(?:(?:spoke|spoken|talked|chatted) (?:with|to)|met with) "
    rf"(?:about |roughly )?{QUANTITY}|(?:had|held|completed) (?:about |roughly )?{QUANTITY}"
    rf"(?: (?!(?:booked|scheduled|planned)\b)[a-z-]+){{0,3}} "
    rf"(?:conversations?|calls?|meetings?)(?!\s+(?:booked|scheduled|planned)\b))\b|"
    rf"^\s*{QUANTITY}(?: (?:actual|completed|customer|client|prospect)){{0,3}} conversations?(?=\s*[.!?;,]|\s*$)",
    re.IGNORECASE,
)
COUNT_REPLY = re.compile(
    rf"^\s*(?:(?:well|um|uh|actually)[,.]?\s+)*(?:i(?: would|['’]d) say\s+)?"
    rf"(?:(?:about|around|roughly|just|only|at least)\s+)?{QUANTITY}\b",
    re.IGNORECASE,
)
OTHER_COUNT = re.compile(
    r"^(?:\s*[.,:]?\s*)(?:that(?:['’]s| (?:is|was))\s+)?(?:(?:people|prospects) "
    r"(?:i |we )?(?:reached|contacted|messaged|texted|emailed|replied|responded|got back)|(?:outreach|emails?|messages?|"
    r"texts?|replies|invitations?|calls (?:booked|scheduled)|meetings (?:booked|scheduled)|"
    r"(?:were |are )?(?:reached|contacted|messaged|texted|emailed|replied|responded)|percent))\b|^\s*%",
    re.IGNORECASE,
)


def is_conversation_count(text: str) -> bool:
    """Recognize explicit requests to count conversations that took place."""
    return bool(CONVERSATION_COUNT.search(text))


def requires_conversation_count(item) -> bool:
    return not getattr(item, "parts_total", 0) and is_conversation_count(item.text)


def conversation_evidence(lines: list[dict]) -> set[int]:
    """Find explicit counts and direct numeric replies to an interviewer asking for that count."""
    found = set()
    count_asked = False
    for line in lines:
        text = line["text"]
        if line["speaker"] == "You":
            count_asked = is_conversation_count(text)
            continue
        if line["speaker"] != "Them":
            continue
        reply = COUNT_REPLY.match(text) if count_asked else None
        if COMPLETED_CONVERSATION.search(text) or (
            reply and not OTHER_COUNT.match(text[reply.end() :])
        ):
            found.add(line["id"])
        count_asked = False
    return found


def terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{2,}", text.lower())) - STOP


def date_value(match: re.Match, year: int) -> date | None:
    try:
        if match["iso"]:
            return date.fromisoformat(match["iso"])
        month = MONTHS[(match["month"] or match["reverse_month"]).lower()]
        day = int(
            cast(re.Match[str], re.match(r"\d+", match["day"] or match["reverse_day"]))[
                0
            ]
        )
        return date(int(match["year"] or year), month, day)
    except ValueError:
        return None


def turn_view(line: dict) -> dict:
    return {key: line[key] for key in ("id", "clock", "text")}


def date_reviews(lines: list[dict], year: int) -> list[dict]:
    """Compare explicit dates only when their surrounding event wording matches."""
    seen: dict[frozenset[str], tuple[date, dict]] = {}
    flags = []
    for line in lines:
        text = line["text"]
        matches = list(DATE.finditer(text))
        for match in matches:
            value = date_value(match, year)
            subject = frozenset(
                terms(text[: match.start()] + " " + text[match.end() :])
            )
            previous = (
                seen.get(subject) if len(matches) == 1 and len(subject) >= 2 else None
            )
            reason = None
            other = None
            reference_ids = [line["id"]]
            if value is None:
                reason = "Invalid calendar date"
            elif (
                match["weekday"]
                and value.strftime("%A").lower() != match["weekday"].lower()
            ):
                reason = "Weekday and date disagree"
            elif previous and previous[0] != value:
                reason = "Two dates for the same wording"
                other = turn_view(previous[1])
                reference_ids.insert(0, previous[1]["id"])
            if reason and not any(
                edit["start"] == match.start()
                and edit["replacement"] == match[0]
                and edit["line_text"] == text
                for edit in line.get("date_reviews", [])
            ):
                flags.append(
                    {
                        "line": turn_view(line),
                        "other": other,
                        "start": match.start(),
                        "heard": match[0],
                        "reason": reason,
                        "reference_ids": reference_ids,
                    }
                )
            if value and len(matches) == 1 and len(subject) >= 2:
                seen[subject] = value, line
    return flags


def plan_review_dates(items, year: int) -> dict[int, list[str]]:
    """Index the dated prep items, including answered ones so ambiguity stays stable."""
    by_day: dict[int, list[str]] = {}
    for item in items:
        if PREP.search(item.text):
            dates = {
                value
                for match in DATE.finditer(item.text)
                if (value := date_value(match, year))
            }
            for day in {value.day for value in dates}:
                by_day.setdefault(day, []).append(item.key)
    return by_day


def plan_review(
    item,
    lines: list[dict],
    year: int | None = None,
    by_day: dict[int, list[str]] | None = None,
) -> dict | None:
    if item.status != "open" or item.manual or not PREP.search(item.text):
        return None
    question = terms(item.text)
    question_dates = (
        {value for m in DATE.finditer(item.text) if (value := date_value(m, year))}
        if year
        else set()
    )
    for line in reversed(lines):
        match = PLAN.match(line["text"].strip())
        if not match:
            continue
        # Keep punctuation within a date (e.g. Dec. 10, 2026) when isolating the first clause.
        event_text = match["event"]
        date_positions = {
            i
            for date_match in DATE.finditer(event_text)
            for i in range(date_match.start(), date_match.end())
        }
        end = next(
            (
                i
                for i, char in enumerate(event_text)
                if char in ".," and i not in date_positions
            ),
            len(event_text),
        )
        clause = event_text[:end]
        trailing_hedge = re.match(
            r",\s*(?:if|unless|maybe|perhaps|possibly)\b",
            event_text[end:],
            re.IGNORECASE,
        )
        if (
            (end == len(event_text) and match["end"] == "?")
            or TENTATIVE.search(clause)
            or trailing_hedge
        ):
            continue
        event_text = re.split(
            r"\s+(?:until|from|to|because|instead|and)\s+", clause, maxsplit=1
        )[0].strip()
        ordinal = ORDINAL.fullmatch(event_text)
        if ordinal:
            day = int(event_text[:-2])
            matches: bool | set[date] = (by_day or {}).get(day) == [item.key] and len(
                question_dates
            ) == 1
        else:
            event = terms(DATE.sub("", event_text)) - {
                "date",
                "meeting",
                "session",
                "event",
                "call",
                "appointment",
            }
            event_dates = (
                {
                    value
                    for m in DATE.finditer(event_text)
                    if (value := date_value(m, year))
                }
                if year
                else set()
            )
            matches = (
                (event and event <= question)
                or (not event and event_dates & question_dates)
            ) and (
                not event_dates or not question_dates or event_dates & question_dates
            )
        if matches:
            if (
                item.plan_review
                and item.plan_review["line"] == line["id"]
                and item.plan_review["text"] == line["text"]
            ):
                return None
            return turn_view(line)
    return None


def answer_review(item, lines: list[dict]) -> dict:
    evidence = []
    missing = []
    if item.answered and not item.manual:
        ids = set(item.decision_lines)
        recorded = [
            line
            for line in lines
            if line["id"] in ids
            and line.get("screened")
            and not line.get("suspect")
            and not line.get("failed")
        ]
        candidates = [line for line in recorded if line["speaker"] == "Them"]
        if requires_conversation_count(item):
            matching_ids = conversation_evidence(recorded)
            candidates = [line for line in candidates if line["id"] in matching_ids]
            if not candidates:
                missing.append("Conversation count in the scoring evidence")
        evidence = [
            {
                **turn_view(line),
                "text": line["text"][:240] + ("…" if len(line["text"]) > 240 else ""),
            }
            for line in candidates[-3:]
        ]
    if (
        (item.answered or item.partial)
        and not item.manual
        and getattr(item, "part_best", [])
    ):
        covered = item.part_covered
        parts = [part for part in item.parts if part.strip()]
        if (
            covered is None
        ):  # older records only distinguish parts that never passed the bar
            covered = [index for index, hits in enumerate(item.part_hits) if hits]
        missing.extend(part for index, part in enumerate(parts) if index not in covered)
    return {"evidence": evidence, "missing": missing}
