"""Replay a saved call in memory and print only allowlisted lines.

Usage: scripts/replay_call.py STATE_JSON --planned-minutes N [--expect 1,2,4] [--nonblank 6] [--trace 6]

Questions come from the state file. There is no questions-file argument. The script never writes the
state file, never stops or saves the call, and never prints line text, names or paths.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import warnings
from datetime import datetime
from pathlib import Path

ATTEMPT_CEILING = 4000
TOKEN_CEILING = 25000000
MAX_MISSING_USAGE = 50
MAX_ATTEMPTS = ATTEMPT_CEILING
MAX_INPUT_TOKENS = TOKEN_CEILING


def _bounded(name: str, default: int, ceiling: int) -> int:
    """An environment override may only lower a cap. It cannot raise it past the ceiling."""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            value = default
    value = max(value, 0)
    value = min(value, ceiling)
    return value


def _apply_caps() -> None:
    global MAX_ATTEMPTS, MAX_INPUT_TOKENS
    MAX_ATTEMPTS = _bounded("REPLAY_MAX_ATTEMPTS", ATTEMPT_CEILING, ATTEMPT_CEILING)
    MAX_INPUT_TOKENS = _bounded("REPLAY_MAX_TOKENS", TOKEN_CEILING, TOKEN_CEILING)


_apply_caps()
KNOWN_PURPOSES = {
    "interviewer",
    "interviewer retry",
    "interviewer reask",
    "answer",
    "answers",
    "stretch",
    "final",
    "contradiction",
}
ALLOW = (
    r"^HEAD [0-9a-f]{40}$",
    r"^ASKNEXT t=\d{1,3}:\d{2} q=(\d{1,3}|none) by=(ai|jev|early|back|order|closing_wait|none)$",
    (
        r"^Q n=\d{1,3} status=(open|ticked|skipped|other) decider=(jev|hand|ai|none|other) "
        r"windows=\d{1,3} lens=[\d,]{0,80} answered=(\d\.\d\d|na) raw=(\d\.\d\d|na) "
        r"scope=(\d\.\d\d|na) parts=[\d.,na]{0,80} early=[01] not_checked=[01]$"
    ),
    r"^Q6 final_open=[01] jobs=\d+ failed=\d+ review_failed=[01] review_blocked=[01]$",
    r"^(COUNT|REQ) [a-z_]{1,32}=\d{1,9}( [a-z_]{1,32}=\d{1,12})*$",
    r"^USAGE attempts=\d+ requests=\d+ failed=\d+ missing_usage=\d+ input_tokens=\d+ est_usd=\d+\.\d{4}$",
    r"^(GATE [a-z0-9_]{1,32}|RESULT) (PASS|FAIL|ABORT|ERROR)( class=[A-Za-z]{1,40})?$",
    r"^STOP state=(completed|failed|timed_out|limit_reached|running)$",
    (
        r"^TRACE q=\d{1,3} i=\d{1,4} win=\d{1,3} len=\d{1,4} phase=(live|stop) "
        r"scope=(\d\.\d\d|na) answered=(\d\.\d\d|na) p0=(\d\.\d\d|na) "
        r"branch=(scope_gate|parts|whole|none)$"
    ),
    r"^DROPPED \d+$",
)

_saved_fd = None
_dropped = 0
_attempts = 0
_settings_before = None
_settings_dirty = False
_provenance_recorded = 0
_provenance_established = 0
_provenance_said = False
_recorded_host = None
_recorded_model = None


class ReplayAbort(Exception):
    pass


class _JevOff(Exception):
    """The engine was asked to start and did not. main exits 2."""


def emit(line: str) -> None:
    """Write one allowlisted line to the saved stdout. Anything else is dropped."""
    global _dropped
    import re

    if _saved_fd is None or not any(re.match(pat, line) for pat in ALLOW):
        _dropped += 1
        return
    os.write(_saved_fd, (line + "\n").encode())


def _num(value) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "na"
    return f"{float(value):.2f}"


def _head() -> str:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        sha = "0" * 40
    return (
        sha
        if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)
        else "0" * 40
    )


def _settings_path() -> Path | None:
    raw = os.environ.get("CALL_COACH_CONFIG")
    if raw:
        return Path(raw)
    if os.environ.get("CALL_COACH_REPLAY_STUB"):
        return None
    return Path.home() / ".config" / "call-coach" / "config.json"


def _settings_digest() -> str:
    """Hash of the settings file. A missing file is a fixed token. Stub mode does not read a home config."""
    path = _settings_path()
    if path is None:
        return "stub"
    if not path.exists():
        return "missing"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _remember_settings() -> None:
    """Take the settings hash once, before the client is built. A later call does not move it."""
    global _settings_before
    if _settings_before is None:
        _settings_before = _settings_digest()


def _require_settings() -> None:
    if _settings_before is None:
        raise ReplayAbort()


def _recorded_text(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _read_provenance(state: dict) -> None:
    """Remember each route field the saved call recorded. A missing field is not compared."""
    global _recorded_host, _recorded_model, _provenance_recorded
    usage = (
        state.get("usage")
        if isinstance(state, dict) and isinstance(state.get("usage"), dict)
        else {}
    )
    host = state.get("sends_text_to") if isinstance(state, dict) else None
    model = usage.get("model") if isinstance(usage, dict) else None
    _recorded_host = _recorded_text(host)
    _recorded_model = _recorded_text(model)
    _provenance_recorded = (
        1 if _recorded_host is not None or _recorded_model is not None else 0
    )


def _call_started(state: dict) -> datetime | None:
    """The start time stored inside the saved call. The state file's own modification time is not used."""
    if not isinstance(state, dict):
        return None
    raw = state.get("started")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return None


def _settings_older_than_call(state: dict) -> bool:
    """True when the settings file was last modified strictly before the call's recorded start."""
    started = _call_started(state)
    path = _settings_path()
    if started is None or path is None or not path.is_file():
        return False
    try:
        return path.stat().st_mtime < started.timestamp()
    except (OSError, OverflowError, ValueError):
        return False


def _emit_provenance_count() -> None:
    global _provenance_said
    if _provenance_said:
        return
    _provenance_said = True
    emit(f"COUNT provenance_established={1 if _provenance_established else 0}")


def _establish_provenance(state: dict) -> None:
    """The approved route, before a client exists. Failure prints the count and stops the run."""
    global _provenance_established
    _provenance_established = 1 if _settings_older_than_call(state) else 0
    if _provenance_established != 1:
        _emit_provenance_count()
        raise ReplayAbort()


def _settings_named() -> tuple[str, str]:
    """Destination host and model named by the settings file now."""
    import httpx

    path = _settings_path()
    data = {}
    if path is not None and path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    raw_jev_cfg = data.get("jev")
    jev_cfg = raw_jev_cfg if isinstance(raw_jev_cfg, dict) else {}
    url = jev_cfg.get("url") or _default_jev_url()
    host = ""
    with contextlib.suppress(Exception):
        host = httpx.URL(str(url)).host or ""
    model = jev_cfg.get("model")
    if not isinstance(model, str) or not model:
        model = "jev-latest"
    return host, model


def _note_provenance() -> None:
    """Abort when a recorded model or a recorded host does not match the settings. Each field stands alone."""
    global _settings_dirty
    host, model = _settings_named()
    if _recorded_model is not None and model != _recorded_model:
        _settings_dirty = True
        raise ReplayAbort()
    if _recorded_host is not None and host != _recorded_host:
        _settings_dirty = True
        raise ReplayAbort()


def _note_settings() -> None:
    """Before a post: the file must still match the hash taken before the client. A difference sticks."""
    global _settings_dirty
    if _settings_before is None:
        raise ReplayAbort()
    if _settings_digest() != _settings_before:
        _settings_dirty = True
    if _settings_dirty:
        raise ReplayAbort()
    _note_provenance()


def _load_runtime(app) -> int:
    """Prepare matching and scoring the way app.main does, without a server, audio, or a writer.
    The path is app.CONFIG_PATH, set from CALL_COACH_CONFIG at import, else the usual config file.
    dev stays off. Limits come from app.thresholds. Interrupted-call recovery is a writer, so it is not run."""
    loaded = 0
    path = app.CONFIG_PATH
    if path.exists():
        app.config.update(json.loads(path.read_text()))
        loaded = 1
    app.config["dev"] = False
    app.limits.update(app.thresholds(app.config))
    return loaded


def _default_jev_url() -> str:
    """The url JevClient uses when settings name none. Read from that function, not copied."""
    import ast
    import inspect
    import textwrap

    from callcoach.jev import JevClient

    tree = ast.parse(textwrap.dedent(inspect.getsource(JevClient.__init__)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(t, ast.Attribute) and t.attr == "url" for t in node.targets
        ):
            continue
        if (
            isinstance(node.value, ast.Call)
            and len(node.value.args) >= 2
            and isinstance(node.value.args[1], ast.Constant)
        ):
            return str(node.value.args[1].value)
    return ""


def _live_body_keys() -> frozenset:
    """The keys of the dict JevClient._ask really posts. Read from that function."""
    import ast
    import inspect
    import textwrap

    from callcoach.jev import JevClient

    tree = ast.parse(textwrap.dedent(inspect.getsource(JevClient._ask)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "body" for t in node.targets):
            continue
        if isinstance(node.value, ast.Dict):
            return frozenset(
                k.value
                for k in node.value.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            )
    return frozenset()


def _settings_host(app) -> str:
    """Host named by the loaded settings, frozen for the run. A later change on the client is a different host."""
    import httpx

    jev_cfg = app.config.get("jev") or {}
    url = jev_cfg.get("url") or _default_jev_url()
    return httpx.URL(str(url)).host or ""


def _check_purpose(purpose: str) -> None:
    if purpose not in KNOWN_PURPOSES:
        raise ReplayAbort()


def _check_caps(jev) -> None:
    global _attempts
    _require_settings()
    _attempts += 1
    stats = getattr(jev, "stats", None)
    tokens = getattr(stats, "input_tokens", 0) or 0
    missing = getattr(stats, "missing_usage", 0) or 0
    # Reaching the token or missing-usage limit allows no further attempt.
    if (
        _attempts > MAX_ATTEMPTS
        or tokens >= MAX_INPUT_TOKENS
        or missing >= MAX_MISSING_USAGE
    ):
        raise ReplayAbort()


def _outgoing_bad(url, body, expected_host: str, body_keys: frozenset) -> bool:
    import httpx

    host: str | None = None
    with contextlib.suppress(Exception):
        host = httpx.URL(str(url)).host or ""
    if host is None or host != expected_host:
        return True
    return not isinstance(body, dict) or set(body) != set(body_keys)


def _guard(jev, expected_host: str | None, body_keys: frozenset) -> None:
    """Caps and purpose on each call. Host and body are checked on the real post, against the frozen host
    and the keys _ask builds, so a guard-made dict cannot satisfy itself."""
    if _settings_before is None:
        _remember_settings()

    def wrap(fn, purpose):
        async def inner(*args, **kwargs):
            _require_settings()
            _check_purpose(kwargs.get("purpose", purpose))
            if expected_host is None:
                _check_caps(jev)
            return await fn(*args, **kwargs)

        return inner

    for name, purpose in (
        ("score", "answers"),
        ("check_interviewer_turn", "interviewer"),
        ("which_of", "interviewer retry"),
        ("restates", "interviewer reask"),
        ("check_answer_turn", "answer"),
        ("contradiction", "contradiction"),
    ):
        if hasattr(jev, name):
            setattr(jev, name, wrap(getattr(jev, name), purpose))
    if hasattr(jev, "_ask"):
        original = jev._ask

        async def ask(purpose, state, questions):
            _check_purpose(purpose)
            return await original(purpose, state, questions)

        jev._ask = ask
    client = getattr(jev, "client", None)
    if expected_host is not None and client is not None and hasattr(client, "post"):
        original_post = client.post

        async def post(url, *args, **kwargs):
            _note_settings()
            if _outgoing_bad(url, kwargs.get("json"), expected_host, body_keys):
                raise ReplayAbort()
            _check_caps(jev)
            return await original_post(url, *args, **kwargs)

        client.post = post


class _Stub:
    """A stand-in that never sends text anywhere. Tests select it with CALL_COACH_REPLAY_STUB."""

    destination = "jev.test"

    def __init__(self):
        from callcoach.jev import Health, LineCheck

        self.health = Health()
        self.check = LineCheck(is_question=0.1, injection=0.0, substantive=0.1)
        self.mode = os.environ.get("CALL_COACH_REPLAY_STUB", "")
        self.requests = 0

    async def check_interviewer_turn(self, *args, **kwargs):
        self.requests += 1
        if self.mode == "match":
            from callcoach.jev import LineCheck

            return LineCheck(
                is_question=0.99,
                match="1",
                match_score=0.99,
                match_margin=0.9,
                substantive=0.99,
                injection=0.0,
            )
        if self.mode == "offlist":
            from callcoach.jev import LineCheck

            return LineCheck(
                is_question=0.99, match=None, substantive=0.99, injection=0.0
            )
        return self.check

    async def check_answer_turn(self, *args, **kwargs):
        return self.check

    async def which_of(self, *args, **kwargs):
        return None, 0.0, 0.0

    async def restates(self, *args, **kwargs):
        return {}

    def matching_groups(self, text, context, items, parents, terms=None):
        return [items] if items else [[]]

    async def score(self, lines, items, **kwargs):
        if self.mode == "explode":
            raise RuntimeError("stub failure")
        if self.mode == "abort":
            raise ReplayAbort()
        self.requests += 1
        from callcoach.jev import score_names, scores_from_names

        names = {
            n
            for item in items
            for n in score_names(item, kwargs.get("with_fit", False))
        }
        return scores_from_names(
            items, {n: 0.1 for n in names}, kwargs.get("with_fit", False)
        )

    async def contradiction(self, *args, **kwargs):
        return {"score": 0.0, "line_id": None}

    def usage(self):
        return {
            "attempts": _attempts,
            "requests": self.requests,
            "failed": 0,
            "missing_usage": 0,
            "input_tokens": 0,
            "estimated_cost_usd": 0.0,
            "by_purpose": {},
        }


def _wipe(item, question_cls) -> None:
    item.status = "open"
    item.manual = False
    item.decided_by = item.decided_at = item.decision_score = None
    item.asked = False
    item.asked_line = item.stretch_end = item.early_line = None
    item.windows = []
    item.high_passes = 0
    item.evidence_rev = item.scored_rev = ""
    item.counted_revs = []
    item.decision_lines = []
    item.pass_lines = []
    item.best_score = item.answered_score = item.fit_score = 0.0
    item.raw_best = item.scope_best = None
    item.decision_window = item.decision_rev = item.decision_scope = (
        item.decision_part0
    ) = None
    item.decision_support = []
    item.early_answer = False
    item.late_answer = False
    item.scope_blocked_revs = {}
    item.not_checked = False
    item.partial_at_stop = False
    item.review_after = None
    item.reopens = 0
    item.skip_reason = None
    item.plan_review = None
    if isinstance(item, question_cls):
        item.clear_parts()


def _reset(app, questions) -> None:
    """Drop saved ticks, asks, loose items and nested follow-ups. The replay starts from the questions and the lines."""
    from callcoach.questions import Question

    for item in questions:
        _wipe(item, Question)
        for child in list(getattr(item, "followups", []) or []):
            _wipe(child, Question)
    app.session.questions = questions
    app.session.scoring_events = []
    app.session.scoring_index = {}
    app.session.scoring_seq = 0
    app.session.loose = []
    app.session.asked = []
    app.session.notices = []
    app.session.problems = []
    app.session.usage = None
    app.session.closing_nudged = False
    app.session.next_override = None
    app.session.next_queue = []
    app.clear_scores()


def _clock(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60}:{total % 60:02d}"


def _asked_bucket(app, key) -> str:
    """A listed question number, a follow-up under one, or an off-list item. Only the first is forbidden on a generic turn."""
    from callcoach.questions import Followup, Question

    try:
        item = app.session.find(str(key))
    except RuntimeError:
        return "offlist"
    if isinstance(item, Question):
        return "listed"
    if isinstance(item, Followup) and item.parent_number is not None:
        return "followup"
    return "offlist"


def _question_line(app, question) -> str:
    spans = question.windows or []
    lens = ",".join(
        str(app.effective_window_end(start, end) - start) for start, end in spans
    )
    status = {"answered": "ticked", "open": "open", "skipped": "skipped"}.get(
        question.status, "other"
    )
    by = question.decided_by or ""
    if by.startswith("jev"):
        decider = "jev"
    elif by == "you":
        decider = "hand"
    elif by == "ai":
        decider = "ai"
    elif not by:
        decider = "none"
    else:
        decider = "other"
    parts = question.part_best if question.parts_total else []
    part_text = ",".join(_num(p) for p in parts) if parts else "na"
    return (
        f"Q n={question.number} status={status} decider={decider} windows={len(spans)} lens={lens} "
        f"answered={_num(question.answered_score)} raw={_num(question.raw_best)} "
        f"scope={_num(question.scope_best)} parts={part_text} "
        f"early={1 if question.early_answer else 0} not_checked={1 if question.not_checked else 0}"
    )


def _req_name(purpose: str) -> str:
    return purpose.lower().replace(" ", "_")


def _emit_reqs(jev) -> None:
    """One REQ line per known purpose, from the client's usage counters. Spaces become underscores."""
    by_purpose: dict[str, dict] = {}
    if jev is not None and hasattr(jev, "usage"):
        by_purpose = jev.usage().get("by_purpose") or {}
    for purpose in sorted(KNOWN_PURPOSES):
        record = by_purpose.get(purpose) or {}
        count = record.get("requests", 0) if isinstance(record, dict) else 0
        emit(f"REQ {_req_name(purpose)}={int(count)}")


def _emit_stop(app) -> None:
    """Whether a Jev ceiling was reached, and how the Stop pass ended."""
    raw = getattr(app.session, "stop_pass", None) or "completed"
    token = {
        "completed": "completed",
        "failed": "failed",
        "timed out": "timed_out",
        "limit reached": "limit_reached",
        "running": "running",
    }.get(raw, "completed")
    limited = 1 if getattr(app.session, "scoring_limit", None) else 0
    emit(f"COUNT limit_reached={limited}")
    emit(f"STOP state={token}")


def _file_count(folder: str | None) -> int:
    if not folder or not os.path.isdir(folder):
        return 0
    total = 0
    for _root, _dirs, files in os.walk(folder):
        total += len(files)
    return total


def _trace(app, traced: int | None, **kwargs):
    global _dropped
    if traced is None or kwargs.get("q") != traced:
        return
    scope, answered, part0 = (
        _num(kwargs.get("scope")),
        _num(kwargs.get("answered")),
        _num(kwargs.get("p0")),
    )
    window, length = kwargs.get("i"), kwargs.get("length")
    if not isinstance(window, int) or not isinstance(length, int):
        return
    phase = kwargs.get("phase") if kwargs.get("phase") in ("live", "stop") else None
    branch = (
        kwargs.get("branch")
        if kwargs.get("branch") in ("scope_gate", "parts", "whole", "none")
        else None
    )
    if phase is None or branch is None:
        _dropped += 1
        return
    emit(
        f"TRACE q={kwargs.get('q')} i={window} win={window} len={length} phase={phase} "
        f"scope={scope} answered={answered} p0={part0} branch={branch}"
    )


async def _run(app, state: dict, planned: int, traced: int | None) -> dict:
    from callcoach import jev as jevmod
    from callcoach.jev import ScoringLimited
    from callcoach.questions import Question

    session = app.session = app.Session()
    session.state = "listening"
    session.planned_minutes = planned
    session.call_id = "replay"
    session.replay_clock = 0.0
    _remember_settings()
    _read_provenance(state)
    _establish_provenance(state)
    _note_provenance()
    questions = [
        app.item_from_record(q, Question) for q in state.get("questions") or []
    ]
    _reset(app, questions)
    loaded = 0
    if os.environ.get("CALL_COACH_REPLAY_STUB"):
        app.jev = _Stub()
        _note_settings()
        _guard(app.jev, None, frozenset())
    else:
        loaded = _load_runtime(app)
        _note_settings()
        app.new_jev()
        if app.jev is None:
            emit(f"COUNT settings_loaded={loaded}")
            emit("RESULT ERROR class=JevOff")
            raise _JevOff()
        _guard(app.jev, _settings_host(app), _live_body_keys())
    jevmod.trace = lambda **kwargs: _trace(app, traced, **kwargs)
    generic = {"listed": 0, "followup": 0, "offlist": 0}
    closing_before = 0
    previous = None
    last_score = -1e9
    try:
        for raw in state.get("lines") or []:
            line = {
                key: raw[key]
                for key in ("id", "speaker", "text", "start", "end")
                if key in raw
            }
            line.setdefault("end", float(line.get("start") or 0) + 1)
            line.update(
                raw=line.get("text", ""),
                clock="00:00:00",
                cut=False,
                segments=1,
                reviewed=True,
                screened=False,
            )
            if raw.get("gap"):
                # Keep the original line index for later evidence, but never review or score a marker.
                line["gap"] = True
                session.lines.append(line)
                continue
            session.lines.append(line)
            session.replay_clock = float(line.get("start") or 0)
            session.next_item()
            try:
                await app.review_line(line)
            except ScoringLimited as limited:
                app.note_scoring_limit(limited)
            if (
                line["speaker"] == "You"
                and app.generic_turn(line.get("text") or "")
                and line.get("asked")
            ):
                generic[_asked_bucket(app, line.get("asked"))] += 1
            app.maybe_closing_nudge()
            if session.replay_clock - last_score >= app.JEV_EVERY:
                try:
                    await app.score_pass(now=session.replay_clock)
                except ScoringLimited as limited:
                    app.note_scoring_limit(limited)
                last_score = session.replay_clock
            nxt, by = session.next_item()
            if (
                session.closing_guard_active()
                and nxt is not None
                and session.in_guarded_closing(nxt)
            ):
                closing_before += 1
            current = (getattr(nxt, "number", None), by)
            if current != previous:
                number = current[0] if isinstance(current[0], int) else "none"
                badge = (
                    current[1]
                    if current[1]
                    in ("ai", "jev", "early", "back", "order", "closing_wait")
                    else "none"
                )
                emit(f"ASKNEXT t={_clock(session.replay_clock)} q={number} by={badge}")
                previous = current
        try:
            await app.final_scores(app.FINAL_SECONDS)
        except ScoringLimited as limited:
            app.note_scoring_limit(limited)
            if limited.kind != "contradiction":
                app.session.stop_pass = "limit reached"
    finally:
        jevmod.trace = None
    return {
        "generic": generic,
        "closing_before": closing_before,
        "settings_loaded": loaded,
    }


def _parse(argv: list[str]) -> tuple[Path, int, list[int], int | None, int | None]:
    if not argv or argv[0].startswith("-"):
        raise ValueError("usage")
    path, planned, expect, nonblank, traced = Path(argv[0]), None, [], None, None
    index = 1
    while index < len(argv):
        flag, index = argv[index], index + 1
        if index >= len(argv):
            raise ValueError("usage")
        value, index = argv[index], index + 1
        if flag == "--planned-minutes":
            planned = int(value)
        elif flag == "--expect":
            expect = [int(part) for part in value.split(",") if part]
        elif flag == "--nonblank":
            nonblank = int(value)
        elif flag == "--trace":
            traced = int(value)
        else:
            raise ValueError("usage")
    if planned is None:
        raise ValueError("usage")
    return path, planned, expect, nonblank, traced


def _whole(value) -> float:
    """A percent's source. Anything that is not a finite number becomes zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    if isinstance(value, float) and not math.isfinite(value):
        return 0.0
    return float(value)


def _emit_ticks(app) -> None:
    """One COUNT line per automatically ticked listed question. Integers only."""
    from callcoach.questions import Question

    for question in app.session.questions:
        if not isinstance(question, Question) or question.decided_by not in (
            "jev",
            "jev at stop",
        ):
            continue
        events = []
        for entry in question.decision_support or []:
            event = app.event_by_id(entry) if isinstance(entry, int) else None
            if event is not None:
                events.append(event)
        last = events[-1] if events else None
        if last is None:
            emit(
                f"COUNT tick_q={question.number} events=0 window=0 score_pct=0 scope_pct=0 lines_n=0 raw_len=0"
            )
            continue
        score = _whole(last.score if last.score is not None else last.part0)
        scope = _whole(last.scope)
        if isinstance(last.raw_start, int) and isinstance(last.raw_end, int):
            raw_len = max(0, last.raw_end - last.raw_start)
        elif isinstance(last.raw_start, int) and last.lines:
            raw_len = max(last.lines) - last.raw_start + 1
        else:
            raw_len = 0
        window = last.window if isinstance(last.window, int) else 0
        emit(
            f"COUNT tick_q={question.number} events={len(events)} window={window} "
            f"score_pct={round(float(score) * 100)} scope_pct={round(float(scope) * 100)} "
            f"lines_n={len(last.lines)} raw_len={raw_len}"
        )


def _emit_open(app) -> None:
    """One COUNT line per open listed question that was asked, plus the once-heard offer count."""
    from callcoach.questions import Question

    for question in app.session.questions:
        if (
            not isinstance(question, Question)
            or question.status != "open"
            or not question.asked
        ):
            continue
        events = [
            event
            for event in getattr(app.session, "scoring_events", [])
            if getattr(event, "key", None) == str(question.key)
        ]
        qualifying = sum(
            1 for event in events if app.event_bars_and_bounds(question, event)
        )
        reopened = int(getattr(question, "reopens", 0) or 0)
        offered = 1 if question.early_answer else 0
        emit(
            f"COUNT open_q={question.number} events={len(events)} qualifying={qualifying} "
            f"reopened={reopened} offered={offered}"
        )
    emit(f"COUNT once_heard_offers={app.once_heard_offer_count()}")


def main(argv: list[str] | None = None) -> int:
    global _saved_fd, _dropped, _attempts
    global \
        _settings_before, \
        _settings_dirty, \
        _provenance_recorded, \
        _provenance_established, \
        _provenance_said
    global _recorded_host, _recorded_model
    argv = list(sys.argv[1:] if argv is None else argv)
    home = clients = None
    saved_out = saved_err = devnull = None
    code = 2
    try:
        path, planned, expect, nonblank, traced = _parse(argv)
        _apply_caps()
        _dropped = 0
        _attempts = 0
        before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        _settings_before = None
        _settings_dirty = False
        _provenance_recorded = 0
        _provenance_established = 0
        _provenance_said = False
        _recorded_host = None
        _recorded_model = None
        _remember_settings()
        home = tempfile.mkdtemp(prefix="cc-replay-home-")
        clients = tempfile.mkdtemp(prefix="cc-replay-clients-")
        os.environ["CALL_COACH_HOME"] = home
        os.environ["CALL_COACH_CLIENTS_DIR"] = clients
        os.environ.pop("CALL_COACH_DEBUG_AUDIO", None)
        saved_out, saved_err = os.dup(1), os.dup(2)
        devnull = os.open(os.devnull, os.O_WRONLY)
        _saved_fd = saved_out
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        logging.disable(logging.CRITICAL)
        warnings.filterwarnings("ignore")
        sys.excepthook = lambda *args: None
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from callcoach import app

        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda _loop, _ctx: None)
        asyncio.set_event_loop(loop)
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("usage")
        emit(f"HEAD {_head()}")
        stats = loop.run_until_complete(_run(app, state, planned, traced))
        tally = app.off_topic_tally()
        for name, count in tally.items():
            emit(f"COUNT {name}={count}")
        ticks_auto, ticks_checked = app.automatic_tick_counts()
        emit(f"COUNT ticks_auto={ticks_auto}")
        emit(f"COUNT ticks_checked={ticks_checked}")
        generic = stats.get("generic") or {}
        emit(f"COUNT generic_listed={generic.get('listed', 0)}")
        emit(f"COUNT generic_followup={generic.get('followup', 0)}")
        emit(f"COUNT generic_offlist={generic.get('offlist', 0)}")
        emit(f"COUNT scope_blocked_offers={app.scope_blocked_offer_count()}")
        emit(f"COUNT late_answer_offers={app.late_answer_offer_count()}")
        emit(f"COUNT closing_before_nudge={stats.get('closing_before', 0)}")
        state_same = hashlib.sha256(path.read_bytes()).hexdigest() == before_hash
        config_same = (not _settings_dirty) and _settings_digest() == _settings_before
        emit(f"COUNT state_unchanged={1 if state_same else 0}")
        emit(f"COUNT config_unchanged={1 if config_same else 0}")
        emit(f"COUNT provenance_recorded={1 if _provenance_recorded else 0}")
        _emit_provenance_count()
        _emit_ticks(app)
        _emit_open(app)
        emit(f"COUNT settings_loaded={stats.get('settings_loaded', 0)}")
        _emit_stop(app)
        _emit_reqs(app.jev)
        for question in app.session.questions:
            emit(_question_line(app, question))
        report = getattr(app.session, "final_jobs", {}).get(
            "6", {"jobs": 0, "failed": 0, "open": 0}
        )
        q6 = next((q for q in app.session.questions if q.number == 6), None)
        emit(
            f"Q6 final_open={1 if q6 is not None and q6.status == 'open' else report.get('open', 0)} "
            f"jobs={report.get('jobs', 0)} failed={report.get('failed', 0)} "
            f"review_failed={1 if app.cache.get('answer_review_failed') else 0} "
            f"review_blocked={1 if app.cache.get('answer_review_blocked') else 0}"
        )
        usage = app.jev.usage() if app.jev else {}
        requests = int(usage.get("requests") or 0)
        engine_on = requests > 0
        offered = []
        for question in app.session.questions:
            ticked = question.status == "answered"
            offered_flag = question.status == "open" and (
                question.early_answer or (question.not_checked and engine_on)
            )
            if ticked or offered_flag:
                offered.append(question.number)
        leftover = _file_count(home) + _file_count(clients)
        emit(f"COUNT home_files={leftover}")
        windowed = any(question.windows for question in app.session.questions)
        generic_listed = int((stats.get("generic") or {}).get("listed", 0))
        gates = {
            "off_topic": all(v == 0 for v in tally.values()),
            "home": leftover == 0,
            "engaged": engine_on and windowed,
            "generic_listed": generic_listed == 0,
            "closing_before": int(stats.get("closing_before", 0)) == 0,
            "config": config_same,
            "dropped": _dropped == 0,
        }
        if expect:
            gates["expect"] = gates["engaged"] and all(
                number in offered for number in expect
            )
        if nonblank is not None:
            target = next(
                (q for q in app.session.questions if q.number == nonblank), None
            )
            gates["nonblank"] = bool(
                target and ((target.raw_best or 0) > 0 or target.answered_score > 0)
            )
        gates["state"] = state_same
        for name, ok in gates.items():
            emit(f"GATE {name} {'PASS' if ok else 'FAIL'}")
        emit(f"DROPPED {_dropped}")
        emit(
            f"USAGE attempts={usage.get('attempts', _attempts)} requests={usage.get('requests', 0)} "
            f"failed={usage.get('failed', 0)} missing_usage={usage.get('missing_usage', 0)} "
            f"input_tokens={usage.get('input_tokens', 0)} est_usd={float(usage.get('estimated_cost_usd', 0)):.4f}"
        )
        code = 0 if all(gates.values()) else 1
        emit(f"RESULT {'PASS' if code == 0 else 'FAIL'}")
    except ReplayAbort:
        _emit_provenance_count()
        emit("RESULT ABORT")
        code = 1
    except _JevOff:
        code = 2
    except Exception as exc:
        emit(f"RESULT ERROR class={type(exc).__name__}")
        code = 2
    finally:
        if saved_out is not None:
            os.dup2(saved_out, 1)
            os.close(saved_out)
        if saved_err is not None:
            os.dup2(saved_err, 2)
            os.close(saved_err)
        if devnull is not None:
            os.close(devnull)
        _saved_fd = None
        for folder in (home, clients):
            if folder and os.path.isdir(folder):
                for root, dirs, files in os.walk(folder, topdown=False):
                    for name in files:
                        os.remove(os.path.join(root, name))
                    for name in dirs:
                        os.rmdir(os.path.join(root, name))
                os.rmdir(folder)
    return code


if __name__ == "__main__":
    sys.exit(main())
