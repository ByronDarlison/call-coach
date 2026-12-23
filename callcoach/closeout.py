"""Private, owner-reviewed actions and filing for Call Coach."""

from __future__ import annotations

import difflib
import hashlib
import html
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from . import commitments, store

CLIENT_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
CLIENT_LINE = re.compile(r"^client:\s*([a-z0-9_-]+)\s*$", re.IGNORECASE)
COMPILED_LINE = re.compile(r"^compiled:\s*.*$", re.IGNORECASE)
ACTION_ID = re.compile(r"[a-f0-9]{20}")
ACTION_TAG = re.compile(r"\s*<!-- call-coach-action:([a-f0-9]{20}) -->")
COLUMNS = ["Item", "Status", "Due", "Owner", "Source"]
STATUSES = ("active", "awaiting_reply", "awaiting_review", "parked", "done")
OPEN = STATUSES[:3]
IN_REVIEW = ("kept", "detected")
MAX_CLIENT_BYTES = 2 * 1024 * 1024
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DUE = re.compile(
    r"\s+(?:by\s+|on\s+)?(20\d\d-\d\d-\d\d|tomorrow|today|(?:next\s+)?"
    + "|(?:next\\s+)?".join(DAYS)
    + r")(?=\s*(?:[.!?,;]|$))",
    re.IGNORECASE,
)
COMMITMENT = re.compile(
    r"\b(I|we)(?:['’]ll|\s+will|\s+am\s+going\s+to|\s+are\s+going\s+to)\s+"
    r"((?!(?:not|never|try|maybe|probably|possibly|consider|see if|look into whether)\b)"
    r"(?:(?<=\d)\.(?=\d)|[^.!?;]){5,350})",
    re.IGNORECASE,
)
DELIVERY = re.compile(
    r"\b(?:I|we)(?:['’]ve|\s+have)?\s+(?:sent|submitted|uploaded|delivered|shared)\b",
    re.IGNORECASE,
)


def digest(value: bytes | str) -> str:
    return hashlib.sha256(
        value.encode() if isinstance(value, str) else value
    ).hexdigest()


def action_id(value: str) -> str:
    return digest(value)[:20]


def short(value, limit: int = 350) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def safe(value: str) -> str:
    escaped = html.escape(short(value, 800), quote=False)
    return re.sub(r"[|~\[\]()!*_#`\\]", lambda m: f"&#{ord(m[0])};", escaped)


def client_root() -> Path:
    return (
        Path(os.environ.get("CALL_COACH_CLIENTS_DIR", Path.home() / "clients"))
        .expanduser()
        .resolve()
    )


def client_name(path: Path) -> str:
    """Read the display heading without opening the rest of the client record."""
    fallback = path.stem.replace("-", " ").replace("_", " ").title()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return fallback
            line = source.readline(4096).decode("utf-8-sig").strip()
    except (OSError, UnicodeDecodeError):
        return fallback
    if line.startswith("# "):
        return short(line[2:].strip("# "), 160) or fallback
    return fallback


def client_options() -> list[dict]:
    root = client_root()
    if not root.is_dir():
        return []
    return [
        {"id": path.stem, "name": client_name(path)}
        for path in sorted(root.glob("*.md"))
        if CLIENT_KEY.fullmatch(path.stem) and not path.is_symlink() and path.is_file()
    ]


def suggested_client(path: Path, text: str) -> str | None:
    _, key = client_metadata(text)
    if not key:
        resolved, root = path.resolve(), client_root()
        if resolved.is_relative_to(root):
            relative = resolved.relative_to(root)
            key = relative.parts[0] if len(relative.parts) > 1 else None
    return key if key and any(item["id"] == key for item in client_options()) else None


def _preamble(text: str):
    """Lines before the first question, section or fence. Metadata lives here, and only in the first 15 lines."""
    for index, line in enumerate(text.splitlines()[:15]):
        if re.match(r"^\s*(?:[-+*]\s|\d+[.)]\s|\x60\x60\x60|~~~|## )", line):
            break
        yield index, line


def client_metadata(text: str) -> tuple[int | None, str | None]:
    """Metadata belongs before any question, section or fenced notes."""
    for index, line in _preamble(text):
        match = CLIENT_LINE.fullmatch(line)
        if match:
            return index, match[1].lower()
    return None, None


def compiled_file(text: str) -> bool:
    """A compiled questions file marks itself with a preamble line `Compiled:`."""
    return any(COMPILED_LINE.fullmatch(line) for _, line in _preamble(text))


def question_text(text: str) -> str:
    """A top-level client or compiled marker is metadata, not an introduction or question."""
    skip = {index for index, line in _preamble(text) if COMPILED_LINE.fullmatch(line)}
    client_index, _ = client_metadata(text)
    if client_index is not None:
        skip.add(client_index)
    if not skip:
        return text
    return "".join(
        line
        for index, line in enumerate(text.splitlines(keepends=True))
        if index not in skip
    )


def client_path(key: str) -> Path:
    if not isinstance(key, str) or not CLIENT_KEY.fullmatch(key):
        raise ValueError("Choose a client from the list.")
    path = client_root() / f"{key}.md"
    if path.is_symlink() or not path.is_file():
        raise ValueError("The selected client file is unavailable.")
    return path


def read_target(path: Path) -> tuple[str, os.stat_result]:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_CLIENT_BYTES:
            raise ValueError(
                "The client file must be a regular Markdown file under 2 MB."
            )
        raw = source.read(MAX_CLIENT_BYTES + 1)
    if len(raw) > MAX_CLIENT_BYTES:
        raise ValueError("The client file is too large to review.")
    return raw.decode("utf-8"), metadata


def cells(line: str) -> list[str]:
    return [
        html.unescape(v.strip()).replace(r"\|", "|")
        for v in re.split(r"(?<!\\)\|", line.strip()[1:-1])
    ]


@dataclass
class Sheet:
    path: Path
    text: str
    lines: list[str]
    end: int
    items: dict[str, dict]

    @classmethod
    def read(cls, key: str) -> Sheet:
        path = client_path(key)
        text, _ = read_target(path)
        lines = text.splitlines(keepends=True)
        headings = [
            i for i, line in enumerate(lines) if line.strip() == "## Outstanding work"
        ]
        if len(headings) != 1:
            raise ValueError("The client file needs one Outstanding work table.")
        section_end = next(
            (
                i
                for i in range(headings[0] + 1, len(lines))
                if lines[i].startswith("## ")
            ),
            len(lines),
        )
        header = next(
            (
                i
                for i in range(headings[0] + 1, section_end)
                if lines[i].strip().startswith("|") and cells(lines[i]) == COLUMNS
            ),
            None,
        )
        if (
            header is None
            or header + 1 >= section_end
            or not re.fullmatch(r"[\s|:\-]+", lines[header + 1])
        ):
            raise ValueError("The Outstanding work table has an unexpected format.")
        items, end = {}, header + 2
        while end < section_end and lines[end].strip().startswith("|"):
            values = cells(lines[end])
            if len(values) != len(COLUMNS):
                raise ValueError("An Outstanding work row has an unexpected format.")
            text_value, status_value, due, owner, source = values
            tag = ACTION_TAG.search(source)
            ident = tag[1] if tag else action_id(f"legacy:{end}:{lines[end]}")
            if ident in items:
                raise ValueError("The client file has duplicate action identifiers.")
            items[ident] = {
                "id": ident,
                "text": text_value.removeprefix("~~").removesuffix("~~")
                if status_value == "done"
                else text_value,
                "status": status_value,
                "owner": owner,
                "due": due,
                "source": ACTION_TAG.sub("", source),
                "index": end,
                "base": digest(lines[end]),
            }
            end += 1
        return cls(path, text, lines, end, items)

    def open_actions(self) -> list[dict]:
        return [
            {k: row[k] for k in ("id", "text", "status", "due", "owner", "base")}
            for row in self.items.values()
            if row["status"] in OPEN
        ]

    def with_review(self, review: dict, recap: str, actions: list[dict]) -> str:
        marker = filed_marker(review["call_id"])
        if marker in self.text:
            raise ValueError("This call was already filed.")
        lines = self.lines.copy()
        newline = "\r\n" if "\r\n" in self.text else "\n"
        added = []
        prior = {row["id"]: row for row in review["prior"]}
        for change in actions:
            ident = change["id"]
            row = self.items.get(ident)
            if ident in prior and (row is None or row["base"] != prior[ident]["base"]):
                raise ValueError(
                    "An earlier action changed. Reopen its current version before editing it."
                )
            if row and ident not in prior:
                raise ValueError("A new action already uses this identifier.")
            source = f"Call Coach {review['date']} ({review['call_id']})"
            if "line" in change:
                source += f", transcript line {change['line'] + 1}"
            if row and row["source"]:
                source = f"{row['source']} · {source}"
            label = safe(change["text"])
            if change["status"] == "done":
                label = f"~~{label}~~"
            updated = (
                f"| {label} | {change['status']} | {change['due']} | {safe(change['owner'])} | "
                f"{html.escape(source, quote=False).replace('|', '&#124;')} <!-- call-coach-action:{ident} --> |"
            )
            if row:
                old = lines[row["index"]]
                ending = (
                    "\r\n"
                    if old.endswith("\r\n")
                    else "\n"
                    if old.endswith("\n")
                    else ""
                )
                lines[row["index"]] = updated + ending
            else:
                added.append(updated + newline)
        if added:
            if self.end and not lines[self.end - 1].endswith("\n"):
                lines[self.end - 1] += newline
            lines[self.end : self.end] = added
        notes = [i for i, line in enumerate(lines) if line.strip() == "## Notes"]
        if len(notes) > 1:
            raise ValueError("The client file has more than one Notes section.")
        entry = (
            f"{newline}{marker}{newline}- **Call Coach {review['date']}:** {safe(recap)} "
            f"(saved call {review['call_id']}){newline}"
        )
        if notes:
            if not lines[notes[0]].endswith("\n"):
                lines[notes[0]] += newline
            lines.insert(notes[0] + 1, entry)
        else:
            lines.extend([f"{newline}{newline}## Notes{newline}", entry])
        return "".join(lines)


def deadline(text: str, day: date) -> tuple[str, str]:
    match = DUE.search(text)
    if not match:
        return text, ""
    when = match[1].lower()
    if when == "today":
        value = day
    elif when == "tomorrow":
        value = day + timedelta(days=1)
    elif when in DAYS:
        value = day + timedelta(days=(DAYS.index(when) - day.weekday()) % 7)
    else:
        try:
            value = date.fromisoformat(when)
        except ValueError:
            return text, ""
    return (text[: match.start()] + text[match.end() :]).strip(" ,."), value.isoformat()


def action_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", text.casefold())) - {
        "the",
        "and",
        "for",
        "with",
        "this",
        "that",
        "will",
        "sent",
        "send",
        "share",
        "shared",
        "have",
        "later",
        "already",
        "yes",
        "done",
        "submit",
        "submitted",
        "upload",
        "uploaded",
        "byron",
    }


def match_prior(text: str, prior: list[dict]) -> dict | None:
    words = action_words(text)
    matches = []
    for row in prior:
        other = action_words(row["text"])
        overlap = words & other
        if overlap and len(overlap) / max(len(other), len(words)) >= 0.55:
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def observe(context: dict, line: dict, call_id: str, day: date) -> None:
    """Suggest only. Speech cannot select a client, approve an edit, or trigger a write."""
    ident = line["id"]
    actions = context["candidates"]
    edited = {a["id"] for a in actions if a.get("decision") != "suggested"}
    previous = {
        a["id"]: a for a in actions if a.get("line") == ident and a["id"] not in edited
    }
    actions[:] = [a for a in actions if a.get("line") != ident or a["id"] in edited]
    if line.get("failed") or line.get("suspect"):
        return
    text = short(line["text"], 1500)
    prior = context["prior"]
    matches = []
    for offset, match in enumerate(COMMITMENT.finditer(text)):
        claim, due = deadline(match[2], day)
        claim = short(claim).strip(" ,.")
        if len(claim.split()) < 2:
            continue
        earlier = match_prior(claim, prior)
        if earlier:
            if due and due != earlier["due"]:
                matches.append(
                    dict(
                        earlier,
                        line=ident,
                        due=due,
                        decision="suggested",
                        kind="update",
                    )
                )
            continue
        owner = "Byron" if line["speaker"] == "You" and match[1].lower() == "i" else ""
        matches.append(
            {
                "id": action_id(f"{call_id}:{ident}:{offset}"),
                "text": claim[0].upper() + claim[1:],
                "owner": owner,
                "due": due,
                "status": "active",
                "line": ident,
                "speaker": line["speaker"],
                "decision": "suggested",
                "kind": "new",
            }
        )
    if DELIVERY.search(text):
        earlier = match_prior(text, prior)
        if earlier and earlier["status"] != "awaiting_review":
            matches.append(
                dict(
                    earlier,
                    line=ident,
                    status="awaiting_review",
                    decision="suggested",
                    kind="update",
                )
            )
    for item in matches:
        if item["id"] in edited:
            continue
        same = next(
            (
                a
                for a in actions
                if a["id"] == item["id"]
                or (
                    a["kind"] == item["kind"] == "new"
                    and a.get("speaker") == item.get("speaker")
                    and (
                        a["text"].casefold() == item["text"].casefold()
                        or bool(action_words(item["text"]))
                        and action_words(a["text"]) == action_words(item["text"])
                    )
                )
            ),
            None,
        )
        if same is not None and same.get("decision") != "suggested":
            continue
        if same is not None:
            if item["kind"] == "update":
                same.update(item)
            elif item["due"]:
                same["due"] = item["due"]
            continue
        actions.append(dict(previous.get(item["id"], {}), **item))
    actions.sort(key=lambda a: a.get("line", 10**9))


def normalize_action(data: dict, *, final: bool) -> dict:
    if not isinstance(data, dict):
        raise ValueError("An action needs a text, owner, and status.")
    ident, text, owner = (
        data.get("id"),
        short(data.get("text")),
        short(data.get("owner"), 100),
    )
    status_value, due = data.get("status", "active"), short(data.get("due"), 30)
    if (
        not isinstance(ident, str)
        or not ACTION_ID.fullmatch(ident)
        or not text
        or (final and not owner)
    ):
        raise ValueError("Each action being filed needs a description and owner.")
    if not isinstance(status_value, str) or status_value not in STATUSES:
        raise ValueError("Choose a valid action status.")
    if due:
        try:
            if date.fromisoformat(due).isoformat() != due:
                raise ValueError()
        except ValueError:
            raise ValueError(
                "Enter a due date as YYYY-MM-DD, or leave it blank."
            ) from None
    return {
        "id": ident,
        "text": text,
        "owner": owner,
        "due": due,
        "status": status_value,
    }


def new_context() -> dict:
    return {
        "client": None,
        "prior": [],
        "chosen": [],
        "candidates": [],
        "participant": "",
    }


def participant_hint(title: str) -> str:
    """Prefill a 1:1 name the owner can confirm; never resolve a group from the client name."""
    name = re.search(
        r"\b(?i:questions for|check-in with) ([A-Z][\w'’ .-]{0,49})(?=,|$)", title
    )
    return name[1].strip() if name else ""


def filed_marker(call_id: str) -> str:
    return f"<!-- call-coach-filed:{call_id} -->"


def review_file(call_id: str) -> Path:
    return store.call_dir(call_id) / "closeout.json"


def read_review(call_id: str) -> dict:
    folder = store.call_dir(call_id)
    if not (folder / "results.json").is_file():
        raise ValueError("The call must save before its review can be filed.")
    path = review_file(call_id)
    if not path.is_file():
        record = json.loads((folder / "results.json").read_text())
        prepare_review(record)
    review = json.loads(path.read_text())
    plan = review.get("plan")
    if (
        review["status"] == "pending"
        and plan
        and review.get("approval_started") == plan["id"]
    ):
        try:
            target = client_path(review["client"])
            current, _ = read_target(target)
        except (OSError, ValueError):
            return review
        if str(target) == plan["destination"] and filed_marker(call_id) in current:
            review.update(status="filed", recap=plan["recap"])
            save_review(review)
    return review


def save_review(review: dict) -> None:
    store.write_atomic(
        review_file(review["call_id"]), json.dumps(review, ensure_ascii=False, indent=2)
    )


def review_lines(call_id: str) -> dict[int, dict]:
    """Use the saved transcript for evidence, including after the next call starts."""
    results = store.call_dir(call_id) / "results.json"
    if not results.is_file():
        raise ValueError("This call must be saved before reviewing its actions.")
    record = json.loads(results.read_text())
    return {
        line["id"]: {key: line.get(key) for key in ("id", "clock", "speaker", "text")}
        for line in record.get("lines", [])
        if type(line.get("id")) is int
        and isinstance(line.get("text"), str)
        and line["text"].strip()
        and not line.get("failed")
        and not line.get("suspect")
        and not line.get("gap")
    }


def named_owner(value) -> bool:
    return bool(short(value)) and short(value).casefold() not in {
        "?",
        "i",
        "we",
        "you",
        "them",
        "tbd",
        "unknown",
        "unassigned",
        "none",
        "n/a",
    }


def edit_review(call_id: str, body: dict) -> None:
    review = read_review(call_id)
    if review["status"] != "pending":
        raise ValueError("This review is already closed.")
    ident = body.get("id")
    items = review["candidates"]
    item = next((a for a in items if a["id"] == ident), None)
    prior = next((a for a in review["prior"] if a["id"] == ident), None)
    if body.get("remove"):
        if not item or item["decision"] not in IN_REVIEW:
            raise ValueError("Choose an agreed action to remove.")
        item["decision"] = "dismissed"
    else:
        if ident is not None and not (item or prior):
            raise ValueError("Choose an action from this call.")
        if not item and sum(a["decision"] in IN_REVIEW for a in items) >= 100:
            raise ValueError("The review already has 100 agreed actions.")
        line = body.get("line")
        if type(line) is not int or line not in review_lines(call_id):
            raise ValueError("Choose a transcript line from this saved call.")
        change = normalize_action(
            {**body, "id": ident or action_id(os.urandom(24).hex())}, final=True
        )
        if not named_owner(change["owner"]):
            raise ValueError(
                "Enter the name of the person or team who owns this action."
            )
        revised = dict(
            change, line=line, decision="kept", kind="update" if prior else "new"
        )
        if prior:
            revised["base"] = prior["base"]
        if item:
            if item.get("line") != line:
                item.pop("proposal_line", None)
            item.update(revised)
        else:
            items.append(revised)
    review.pop("plan", None)
    review.pop("approval_started", None)
    save_review(review)


def improvement_findings(record: dict, context: dict) -> list[dict]:
    findings = []
    missing = [
        str(line["id"] + 1) for line in record.get("lines", []) if line.get("failed")
    ]
    if missing:
        findings.append(
            {
                "key": "transcription-gap",
                "kind": "Software",
                "evidence": f"Speech was not transcribed on {len(missing)} line(s): {', '.join(missing[:15])}.",
                "change": "Trace the transcription failure and make its retry recover the missing speech.",
                "check": "Repeat the failure case and check that missing speech is recovered or reported.",
            }
        )
    warnings = record.get("problems", [])
    for prefix, key, change, check in (
        (
            "Saved privately, but not next to",
            "results-copy",
            "Find why the results copy failed and surface the retry.",
            "Force a copy failure and verify the private result remains readable.",
        ),
        (
            "Saved, but the history",
            "history-save",
            "Trace the history update and verify recovery.",
            "Reopen the app after the index write fails and find the call in history.",
        ),
        (
            "Final Jev check",
            "final-check",
            "Check where the final question pass failed.",
            "Replay the question-check failure and verify the result reports the gap.",
        ),
        (
            "Stopping audio failed",
            "audio-stop",
            "Trace the audio stop failure and preserve the final speech.",
            "Stop while speech is buffered and verify the saved transcript contains it.",
        ),
    ):
        if any(warning.startswith(prefix) for warning in warnings):
            findings.append(
                {
                    "key": key,
                    "kind": "Software",
                    "evidence": prefix + ". See the saved call warning.",
                    "change": change,
                    "check": check,
                }
            )
    unresolved = [
        a for a in context["candidates"] if a["decision"] == "kept" and not a["owner"]
    ]
    if unresolved:
        lines = ", ".join(
            str(a["line"] + 1) for a in unresolved if isinstance(a.get("line"), int)
        )
        findings.append(
            {
                "key": "readback-owner-missing",
                "kind": "Workflow",
                "evidence": f"{len(unresolved)} kept action(s) lack an owner"
                + (f" at lines {lines}." if lines else "."),
                "change": "Confirm who owns each action during read-back.",
                "check": "On the next call, check that each kept action has a named owner.",
            }
        )
    corrections = [
        a
        for a in context["candidates"]
        if a.get("edited") or a.get("decision") == "dismissed"
    ]
    if corrections:
        findings.append(
            {
                "key": "action-suggestion-correction",
                "kind": "Software",
                "evidence": f"You corrected or dismissed {len(corrections)} action suggestion(s).",
                "change": "Check the cited lines and tighten the commitment rule if the same miss recurs.",
                "check": "Replay the examples and verify that only real commitments are suggested.",
            }
        )
    return findings


def log_findings(call_id: str, findings: list[dict]) -> None:
    if not findings:
        return
    path = store.SUPPORT / "improvements.json"
    log = json.loads(path.read_text()) if path.is_file() else {}
    changed = False
    for finding in findings:
        entry = log.setdefault(finding["key"], dict(finding, occurrences={}))
        if entry["occurrences"].get(call_id) != finding["evidence"]:
            entry["occurrences"][call_id] = finding["evidence"]
            changed = True
    if not changed:
        return
    store.write_atomic(path, json.dumps(log, ensure_ascii=False, indent=2))


def prepare_review(record: dict) -> None:
    call_id = record["call_id"]
    if review_file(call_id).is_file():
        return
    context = record.get("action_context") or new_context()
    drafts = [
        item
        for item in context["candidates"]
        if item["decision"] in ("kept", "dismissed")
    ]
    day = date.fromisoformat(record["started"][:10])
    shown = {(item.get("line"), item["kind"]) for item in drafts}
    occupied = {item["id"] for item in drafts}
    seen = set()
    for line, phrase, proposal in commitments.detect(record.get("lines", [])):
        if len(drafts) >= 100 or (line["id"], "new") in shown:
            continue
        owner = "Byron" if line["speaker"] == "You" else context.get("participant", "")
        text, due = deadline(short(phrase), day)
        words = frozenset(action_words(text))
        if not words or (owner, words) in seen:
            continue
        old = match_prior(text, context["prior"])
        if old:
            if not due or due == old["due"] or old["id"] in occupied:
                continue
            action = dict(old, due=due, kind="update")
        else:
            action = {
                "id": action_id(f"{call_id}:stop:{line['id']}"),
                "text": text[0].upper() + text[1:],
                "owner": owner,
                "due": due,
                "status": "active",
                "kind": "new",
            }
        action.update(line=line["id"], speaker=line["speaker"], decision="detected")
        if proposal is not None:
            action["proposal_line"] = proposal
        occupied.add(action["id"])
        seen.add((owner, words))
        drafts.append(action)
    review = {
        **context,
        "call_id": call_id,
        "date": record["started"][:10],
        "title": record["title"],
        "recap": "",
        "status": "pending",
        "candidates": drafts,
        "findings": improvement_findings(record, context),
    }
    save_review(review)


def preview(call_id: str, recap: str, raw_actions) -> dict:
    review = read_review(call_id)
    if review["status"] in ("filed", "canceled"):
        raise ValueError("This review is already closed.")
    if not review["client"]:
        raise ValueError("This call has no client file.")
    if not isinstance(raw_actions, list) or len(raw_actions) > 100:
        raise ValueError("Select up to 100 actions in the review.")
    ids = [row.get("id") if isinstance(row, dict) else row for row in raw_actions]
    if any(not isinstance(ident, str) for ident in ids) or len(set(ids)) != len(ids):
        raise ValueError("An action appears more than once in the review.")
    agreed = {a["id"]: a for a in review["candidates"] if a["decision"] in IN_REVIEW}
    if set(ids) != set(agreed):
        raise ValueError("Review every agreed action before previewing the file.")
    actions = []
    lines = review_lines(call_id)
    evidence_ids: set[int] = set()
    for ident in ids:
        item = agreed[ident]
        line = item.get("line")
        if not named_owner(item["owner"]) or type(line) is not int or line not in lines:
            raise ValueError(
                "Give every agreed action a named owner and a transcript line."
            )
        proposal = item.get("proposal_line")
        if proposal is not None and proposal not in lines:
            raise ValueError(
                "The request for an agreed action changed. Review the transcript line."
            )
        evidence_ids.update([line] if proposal is None else [line, proposal])
        actions.append(dict(normalize_action(item, final=True), line=line))
    recap = short(recap, 800) or short(
        " ".join(f"{a['owner']}: {a['text']}" for a in actions), 800
    )
    recap = recap or "No agreed actions recorded."
    sheet = Sheet.read(review["client"])
    changed = sheet.with_review(review, recap, actions)
    plan = {
        "before": digest(sheet.text),
        "after": digest(changed),
        "recap": recap,
        "actions": actions,
        "destination": str(sheet.path),
        "call_id": call_id,
        "evidence": {
            str(line): digest(json.dumps(lines[line], sort_keys=True))
            for line in evidence_ids
        },
    }
    plan["id"] = digest(json.dumps(plan, sort_keys=True))
    review["plan"] = plan
    review.pop("approval_started", None)
    save_review(review)
    diff = "".join(
        difflib.unified_diff(
            sheet.text.splitlines(keepends=True),
            changed.splitlines(keepends=True),
            fromfile="Before",
            tofile="After",
            n=1,
        )
    )
    return {"id": plan["id"], "destination": plan["destination"], "diff": diff}


def replace_reviewed(path: Path, expected: str, changed: str) -> None:
    before, metadata = read_target(path)
    if digest(before) != expected:
        raise ValueError(
            "The client file changed. Refresh the proposal and review it again."
        )
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as dest:
            dest.write(changed.encode())
            os.fchmod(dest.fileno(), stat.S_IMODE(metadata.st_mode))
            dest.flush()
            os.fsync(dest.fileno())
        current, current_stat = read_target(path)
        if (current_stat.st_dev, current_stat.st_ino) != (
            metadata.st_dev,
            metadata.st_ino,
        ) or digest(current) != expected:
            raise ValueError(
                "The client file changed. Refresh the proposal and review it again."
            )
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def approve(call_id: str, plan_id: str) -> dict:
    review = read_review(call_id)
    plan = review.get("plan")
    if review["status"] == "filed" and plan and plan["id"] == plan_id:
        return {"destination": plan["destination"]}
    if review["status"] != "pending" or not plan or plan_id != plan["id"]:
        raise ValueError("Review the exact file changes before approving.")
    sheet = Sheet.read(review["client"])
    if str(sheet.path) != plan["destination"]:
        raise ValueError("The client destination changed. Review it again.")
    current = digest(sheet.text)
    already_written = (
        review.get("approval_started") == plan_id
        and filed_marker(call_id) in sheet.text
    )
    if not already_written:
        lines = review_lines(call_id)
        evidence = plan.get("evidence")
        if evidence is None or any(
            int(line) not in lines
            or digest(json.dumps(lines[int(line)], sort_keys=True)) != expected
            for line, expected in evidence.items()
        ):
            raise ValueError(
                "The transcript evidence changed. Review the file changes again."
            )
        if current != plan["before"]:
            raise ValueError(
                "The client file changed. Refresh the proposal and review it again."
            )
        changed = sheet.with_review(review, plan["recap"], plan["actions"])
        if digest(changed) != plan["after"]:
            raise ValueError("The proposal changed. Review it again.")
        review["approval_started"] = plan_id
        save_review(review)
        replace_reviewed(sheet.path, plan["before"], changed)
    review.update(status="filed", recap=plan["recap"])
    save_review(review)
    return {"destination": plan["destination"]}


def cancel(call_id: str) -> None:
    review = read_review(call_id)
    if review["status"] != "pending":
        raise ValueError("This review is already closed.")
    review["status"] = "canceled"
    review.pop("plan", None)
    review.pop("approval_started", None)
    save_review(review)
