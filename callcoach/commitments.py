"""Find high-evidence action candidates in finalized speech on this Mac."""

import re

# A finite set of concrete next steps keeps conversational promises to talk or think out of the recap.
VERB = (
    r"(?:ask|book|bring|build|call|check|choose|complete|confirm|deliver|determine|draft|email|"
    r"find|finish|follow up|get|interview|look up|meet|post|prepare|put together|review|run|"
    r"schedule|send|set up|speak|submit|update|upload|write|arrive|be there at)"
)
LEAD = r"(?:(?:okay|ok|and|so|yeah|yes|right|well|um|then)\b[ ,:-]*)*"
PROMISE = re.compile(
    r"^"
    + LEAD
    + r"I(?:['’]ll| will|(?:['’]m| am) going to) (?P<action>"
    + VERB
    + r"\b.+)",
    re.IGNORECASE,
)
PLAN = re.compile(
    r"^"
    + LEAD
    + r"I(?:(?: think)? I['’]d|['’]d|(?: would say I)? need to) (?P<action>"
    + VERB
    + r"\b.+)",
    re.IGNORECASE,
)
FRAME = re.compile(
    r"^.{0,65}?what I(?:['’]m| am) going to do(?P<when> (?:on|by|before) [^?!.]+?)? is "
    r"(?P<action>" + VERB + r"\b.+)",
    re.IGNORECASE,
)
REQUEST = re.compile(
    r"^" + LEAD + r"(?:can|could|will|would) you (?P<action>" + VERB + r"\b.+?)\?$",
    re.IGNORECASE,
)
REPLY = re.compile(
    r"^\s*(?:perfect|agreed|sounds good|that works|yes|absolutely|sure|okay|ok)\b",
    re.IGNORECASE,
)
ACCEPT_REQUEST = re.compile(
    r"^\s*(?:(?:yes|sure|absolutely|okay|ok)\b[ ,.!-]*)?"
    r"(?:I (?:can|will)|I['’]ll) (?:do|handle|take care of) (?:it|that)\b",
    re.IGNORECASE,
)
NEXT_STEPS = re.compile(
    r"\b(?:next steps?|follow.up|next (?:call|meeting)|between now and|"
    r"before (?:we meet|then)|what (?:could|can|will|would) (?:you|we) (?:do|take))\b",
    re.IGNORECASE,
)
TIME = re.compile(
    r"\b(?:(?:by|before|on|at) (?:next |this )?(?:\d+(?:[:.]\d{2})?|Monday|Tuesday|"
    r"Wednesday|Thursday|Friday|Saturday|Sunday)|next (?:week|month|call|meeting)|today|tomorrow)\b",
    re.IGNORECASE,
)
CONDITIONAL = re.compile(
    r"\b(?:if|unless|hypothetically|for example|what if|assuming|depending on|"
    r"probably|possibly|might|maybe|could be|try to)\b",
    re.IGNORECASE,
)
REPORTED = re.compile(
    r"\b(?:said|told me|used to|I was like|they were like|we were like)\b",
    re.IGNORECASE,
)
ILLUSTRATION = re.compile(
    r"\b(?:look at it as|imagine|let['’]s say|think of it as|you tell yourself)\b",
    re.IGNORECASE,
)
REJECT_REPLY = re.compile(
    r"\b(?:but|maybe|not sure|can['’]t|won['’]t|don['’]t|if|let me think)\b",
    re.IGNORECASE,
)


def sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", text.strip())


def _statement(text: str, contextual: bool, accepted: bool) -> str | None:
    if ILLUSTRATION.search(text):
        return None
    heard_time = bool(TIME.search(text))
    for sentence in sentences(text):
        if (
            sentence.endswith("?")
            or CONDITIONAL.search(sentence)
            or REPORTED.search(sentence)
        ):
            continue
        clause = sentence.rstrip(' .!;,"“”')
        match = FRAME.match(clause)
        if match:
            return match["action"] + (match["when"] or "")
        match = PROMISE.match(clause)
        if match and (accepted or contextual or heard_time):
            return match["action"]
        match = PLAN.match(clause)
        if match and contextual and accepted:
            return match["action"]
    return None


def detect(lines: list[dict]) -> list[tuple[dict, str, int | None]]:
    """Return the owning speaker's turn, action text, and an optional proposal line."""
    usable = [
        line
        for line in lines
        if type(line.get("id")) is int
        and line.get("speaker") in ("You", "Them")
        and isinstance(line.get("text"), str)
        and line["text"].strip()
        and not line.get("failed")
        and not line.get("suspect")
    ]
    found: list[tuple[dict, str, int | None]] = []
    for i, line in enumerate(usable):
        context = usable[max(0, i - 5) : i]
        later = usable[i + 1 : i + 4]
        other = next(
            (turn for turn in later if turn["speaker"] != line["speaker"]), None
        )
        accepted = bool(
            other
            and REPLY.match(other["text"])
            and not REJECT_REPLY.search(sentences(other["text"])[0])
        )
        in_next_steps = any(NEXT_STEPS.search(turn["text"]) for turn in context)
        action = _statement(line["text"], in_next_steps, accepted)
        if action:
            found.append((line, action, None))
            continue
        if (
            i
            and ACCEPT_REQUEST.match(line["text"])
            and not REJECT_REPLY.search(line["text"])
        ):
            previous = usable[i - 1]
            proposal = REQUEST.fullmatch(previous["text"].strip())
            if (
                previous["speaker"] != line["speaker"]
                and proposal
                and not CONDITIONAL.search(proposal["action"])
            ):
                found.append((line, proposal["action"], previous["id"]))
    return found
