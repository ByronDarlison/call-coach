"""Read pinned reminders for the owner page.

The patterns file is a fixed relative path under the clients root. This module only reads it.
Reminder text stays out of logs, errors, and every payload except the owner browser.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from . import closeout
from .questions import HEADING, LIST_ITEM, MAX_REMINDER_CHARS, MAX_REMINDERS, plain

PATTERNS_NAME = "coaching-patterns.md"
MAX_FOCUS_BYTES = 256 * 1024
SECTION = "focus for the next call"


def private_file(name: str) -> Path:
    """A fixed file under client_root()/internal. The name is one segment, never a path."""
    if (
        not isinstance(name, str)
        or name in ("", ".", "..")
        or "/" in name
        or "\\" in name
    ):
        raise ValueError("The private file name is not valid.")
    return closeout.client_root() / "internal" / name


def _os_state(exc: OSError) -> str:
    if isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM):
        return "denied"
    if exc.errno == errno.ENOENT:
        return "missing"
    return "malformed"


def read_private_text(name: str) -> tuple[str, str]:
    """Return (state, text). Text is set only when the file is a small regular UTF-8 file."""
    try:
        path = private_file(name)
        root = closeout.client_root()
        internal = root / "internal"
        if internal.is_symlink():
            return "malformed", ""
        if not internal.exists():
            return "missing", ""
        if not internal.is_dir() or internal.resolve() != (root / "internal").resolve():
            return "malformed", ""
        if path.is_symlink():
            return "malformed", ""
        if not path.exists():
            return "missing", ""
        if path.resolve().parent != internal.resolve():
            return "malformed", ""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except ValueError:
        return "malformed", ""
    except OSError as exc:
        return _os_state(exc), ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FOCUS_BYTES:
            return "malformed", ""
        raw = os.read(fd, MAX_FOCUS_BYTES + 1)
    except OSError as exc:
        return _os_state(exc), ""
    finally:
        os.close(fd)
    if len(raw) > MAX_FOCUS_BYTES:
        return "malformed", ""
    try:
        return "ok", raw.decode("utf-8")
    except UnicodeDecodeError:
        return "malformed", ""


def parse_patterns(text: str) -> dict:
    """The first 'Focus for the next call' heading, up to the next heading. At most three items."""
    found = False
    items: list[str] = []
    for line in text.splitlines():
        heading = HEADING.match(line)
        if heading:
            if found:
                break
            if heading.group(2).strip().casefold() == SECTION:
                found = True
            continue
        if not found:
            continue
        match = LIST_ITEM.match(line)
        if not match or match.group(1):
            continue
        item = plain(match.group(2))
        if not item:
            continue
        if len(item) > MAX_REMINDER_CHARS:
            return {"state": "malformed", "items": []}
        items.append(item)
    if not found:
        return {"state": "malformed", "items": []}
    if not items:
        return {"state": "empty", "items": []}
    return {"state": "ok", "items": items[:MAX_REMINDERS]}


def resolve(reminders: list[str], *, no_client: bool) -> dict:
    """Questions-file reminders replace the patterns file. Any other state leaves the call usable."""
    chosen = [plain(item) for item in reminders if plain(item)]
    if any(len(item) > MAX_REMINDER_CHARS for item in chosen):
        return {
            "state": "malformed",
            "items": [],
            "source": "questions",
            "no_client": bool(no_client),
        }
    if chosen:
        return {
            "state": "ok",
            "items": chosen[:MAX_REMINDERS],
            "source": "questions",
            "no_client": bool(no_client),
        }
    state, text = read_private_text(PATTERNS_NAME)
    if state != "ok":
        return {
            "state": state,
            "items": [],
            "source": "patterns",
            "no_client": bool(no_client),
        }
    parsed = parse_patterns(text)
    parsed["source"] = "patterns"
    parsed["no_client"] = bool(no_client)
    return parsed
