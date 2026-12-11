"""Replay a saved call in memory and print only allowlisted lines.

Usage: scripts/replay_call.py STATE_JSON --planned-minutes N [--expect 1,2,4] [--nonblank 6] [--trace 6]

Questions come from the state file. There is no questions-file argument. The script never writes the
state file, never stops or saves the call, and never prints line text, names or paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

MAX_ATTEMPTS = int(os.environ.get("REPLAY_MAX_ATTEMPTS", "4000"))
MAX_INPUT_TOKENS = int(os.environ.get("REPLAY_MAX_TOKENS", "25000000"))
MAX_MISSING_USAGE = 50
KNOWN_PURPOSES = {
    "interviewer", "interviewer retry", "interviewer reask", "answer", "answers",
    "stretch", "final", "contradiction",
}
ALLOW = (
    r"^HEAD [0-9a-f]{40}$",
    r"^ASKNEXT t=\d{1,3}:\d{2} q=(\d{1,3}|none) by=(ai|jev|early|back|order|closing_wait|none)$",
    r"^Q n=\d{1,3} status=(open|ticked|skipped|other) decider=(jev|hand|ai|none|other) "
    r"windows=\d{1,3} lens=[\d,]{0,80} answered=(\d\.\d\d|na) raw=(\d\.\d\d|na) "
    r"scope=(\d\.\d\d|na) parts=[\d.,na]{0,80} early=[01] not_checked=[01]$",
    r"^Q6 final_open=[01] jobs=\d+ failed=\d+ review_failed=[01] review_blocked=[01]$",
    r"^(COUNT|REQ) [a-z_]{1,32}=\d{1,9}( [a-z_]{1,32}=\d{1,12})*$",
    r"^USAGE attempts=\d+ requests=\d+ failed=\d+ missing_usage=\d+ input_tokens=\d+ est_usd=\d+\.\d{4}$",
    r"^(GATE [a-z0-9_]{1,32}|RESULT) (PASS|FAIL|ABORT|ERROR)( class=[A-Za-z]{1,40})?$",
    r"^TRACE q=\d{1,3} i=\d{1,4} win=\d{1,3} len=\d{1,4} phase=(live|stop) "
    r"scope=(\d\.\d\d|na) answered=(\d\.\d\d|na) p0=(\d\.\d\d|na) "
    r"branch=(scope_gate|parts|whole|none)$",
    r"^DROPPED \d+$",
)

_saved_fd = None
_dropped = 0
_attempts = 0


class ReplayAbort(Exception):
    pass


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
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        sha = "0" * 40
    return sha if len(sha) == 40 and all(c in "0123456789abcdef" for c in sha) else "0" * 40


def _config_unchanged(started: float) -> int:
    if os.environ.get("CALL_COACH_REPLAY_STUB"):
        return 1
    raw = os.environ.get("CALL_COACH_CONFIG")
    path = Path(raw) if raw else Path.home() / ".config" / "call-coach" / "config.json"
    if not path.exists():
        return 1
    return 1 if path.stat().st_mtime < started else 0


def _before_send(jev, purpose: str, host: str | None = None, body: dict | None = None) -> None:
    global _attempts
    _attempts += 1
    stats = getattr(jev, "stats", None)
    tokens = getattr(stats, "input_tokens", 0) or 0
    missing = getattr(stats, "missing_usage", 0) or 0
    destination = getattr(jev, "destination", None)
    bad_host = host is not None and destination is not None and host != destination
    bad_body = body is not None and set(body) != {"model", "state", "questions"}
    if (_attempts > MAX_ATTEMPTS or tokens > MAX_INPUT_TOKENS or missing > MAX_MISSING_USAGE
            or purpose not in KNOWN_PURPOSES or bad_host or bad_body):
        emit("RESULT ABORT")
        raise ReplayAbort()


def _guard(jev) -> None:
    destination = getattr(jev, "destination", None)

    def wrap(fn, purpose):
        async def inner(*args, **kwargs):
            _before_send(jev, kwargs.get("purpose", purpose), destination)
            return await fn(*args, **kwargs)
        return inner

    for name, purpose in (
        ("score", "answers"), ("check_interviewer_turn", "interviewer"), ("which_of", "interviewer retry"),
        ("restates", "interviewer reask"), ("check_answer_turn", "answer"), ("contradiction", "contradiction"),
    ):
        if hasattr(jev, name):
            setattr(jev, name, wrap(getattr(jev, name), purpose))
    if hasattr(jev, "_ask"):
        original = jev._ask

        async def ask(purpose, state, questions):
            body = {"model": getattr(jev, "model", "jev-latest"), "state": state, "questions": questions}
            _before_send(jev, purpose, destination, body)
            return await original(purpose, state, questions)

        jev._ask = ask


class _Stub:
    """A stand-in that never sends text anywhere. Tests select it with CALL_COACH_REPLAY_STUB."""

    destination = "jev.test"

    def __init__(self):
        from callcoach.jev import Health, LineCheck
        self.health = Health()
        self.check = LineCheck(is_question=0.1, injection=0.0, substantive=0.1)
        self.mode = os.environ.get("CALL_COACH_REPLAY_STUB", "")

    async def check_interviewer_turn(self, *args, **kwargs):
        if self.mode == "match":
            from callcoach.jev import LineCheck
            return LineCheck(is_question=0.99, match="1", match_score=0.99, match_margin=0.9,
                             substantive=0.99, injection=0.0)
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
        from callcoach.jev import scores_from_names, score_names
        names = {n for item in items for n in score_names(item, kwargs.get("with_fit", False))}
        return scores_from_names(items, {n: 0.1 for n in names}, kwargs.get("with_fit", False))

    async def contradiction(self, *args, **kwargs):
        return {"score": 0.0, "line_id": None}

    def usage(self):
        return {"attempts": _attempts, "requests": 0, "failed": 0, "missing_usage": 0,
                "input_tokens": 0, "estimated_cost_usd": 0.0}


def _reset(app, questions) -> None:
    """Drop saved ticks, asks and loose items. The replay starts from the questions and the lines."""
    from callcoach.questions import Question
    for item in questions:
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
        item.decision_window = item.decision_rev = item.decision_scope = item.decision_part0 = None
        item.decision_support = []
        item.early_answer = False
        item.not_checked = False
        item.partial_at_stop = False
        item.review_after = None
        item.skip_reason = None
        item.plan_review = None
        if isinstance(item, Question):
            item.clear_parts()
    app.session.questions = questions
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


def _question_line(app, question) -> str:
    spans = question.windows or []
    lens = ",".join(str((end - start) if isinstance(end, int) else 0) for start, end in spans)
    status = {"answered": "ticked", "open": "open", "skipped": "skipped"}.get(question.status, "other")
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
    return (f"Q n={question.number} status={status} decider={decider} windows={len(spans)} lens={lens} "
            f"answered={_num(question.answered_score)} raw={_num(question.raw_best)} "
            f"scope={_num(question.scope_best)} parts={part_text} "
            f"early={1 if question.early_answer else 0} not_checked={1 if question.not_checked else 0}")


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
        _dropped += 1
        return
    scope, answered, part0 = (_num(kwargs.get("scope")), _num(kwargs.get("answered")), _num(kwargs.get("p0")))
    window, length = kwargs.get("i"), kwargs.get("length")
    if not isinstance(window, int) or not isinstance(length, int):
        _dropped += 1
        return
    phase = kwargs.get("phase") if kwargs.get("phase") in ("live", "stop") else None
    branch = kwargs.get("branch") if kwargs.get("branch") in ("scope_gate", "parts", "whole", "none") else None
    if phase is None or branch is None:
        _dropped += 1
        return
    emit(f"TRACE q={kwargs.get('q')} i={window} win={window} len={length} phase={phase} "
         f"scope={scope} answered={answered} p0={part0} branch={branch}")


async def _run(app, state: dict, planned: int, traced: int | None) -> dict:
    from callcoach.questions import Question
    from callcoach import jev as jevmod
    session = app.session = app.Session()
    session.state = "listening"
    session.planned_minutes = planned
    session.call_id = "replay"
    session.replay_clock = 0.0
    questions = [app.item_from_record(q, Question) for q in state.get("questions") or []]
    _reset(app, questions)
    if os.environ.get("CALL_COACH_REPLAY_STUB"):
        app.jev = _Stub()
    else:
        app.new_jev()
    _guard(app.jev)
    jevmod.trace = lambda **kwargs: _trace(app, traced, **kwargs)
    generic_hits = 0
    closing_before = 0
    purposes: dict[str, int] = {}
    previous = None
    last_score = -1e9
    try:
        for raw in state.get("lines") or []:
            line = {key: raw[key] for key in ("id", "speaker", "text", "start", "end") if key in raw}
            line.setdefault("end", float(line.get("start") or 0) + 1)
            line.update(raw=line.get("text", ""), clock="00:00:00", cut=False, segments=1,
                        reviewed=True, screened=False)
            session.lines.append(line)
            session.replay_clock = float(line.get("start") or 0)
            before = session.next_item()
            await app.review_line(line)
            if line["speaker"] == "You" and app.generic_turn(line.get("text") or "") and line.get("asked"):
                generic_hits += 1
            app.maybe_closing_nudge()
            if session.replay_clock - last_score >= app.JEV_EVERY:
                await app.score_pass(now=session.replay_clock)
                last_score = session.replay_clock
            nxt, by = session.next_item()
            if session.closing_guard_active() and nxt is not None and session.in_guarded_closing(nxt):
                closing_before += 1
            current = (getattr(nxt, "number", None), by)
            if current != previous:
                number = current[0] if isinstance(current[0], int) else "none"
                badge = current[1] if current[1] in ("ai", "jev", "early", "back", "order", "closing_wait") else "none"
                emit(f"ASKNEXT t={_clock(session.replay_clock)} q={number} by={badge}")
                previous = current
        await app.final_scores(app.FINAL_SECONDS)
    finally:
        jevmod.trace = None
    return {"generic_hits": generic_hits, "closing_before": closing_before, "purposes": purposes}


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


def main(argv: list[str] | None = None) -> int:
    global _saved_fd, _dropped, _attempts, MAX_ATTEMPTS, MAX_INPUT_TOKENS
    argv = list(sys.argv[1:] if argv is None else argv)
    home = clients = None
    saved_out = saved_err = devnull = None
    code = 2
    try:
        path, planned, expect, nonblank, traced = _parse(argv)
        started = path.stat().st_mtime
        before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        before_mtime = path.stat().st_mtime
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
        emit(f"COUNT generic_matches={stats.get('generic_hits', 0)}")
        emit(f"COUNT closing_before_nudge={stats.get('closing_before', 0)}")
        emit(f"COUNT state_unchanged={1 if hashlib.sha256(path.read_bytes()).hexdigest() == before_hash and path.stat().st_mtime == before_mtime else 0}")
        emit(f"COUNT config_unchanged={_config_unchanged(started)}")
        for question in app.session.questions:
            emit(_question_line(app, question))
        report = getattr(app.session, "final_jobs", {}).get("6", {"jobs": 0, "failed": 0, "open": 0})
        q6 = next((q for q in app.session.questions if q.number == 6), None)
        emit(f"Q6 final_open={1 if q6 is not None and q6.status == 'open' else report.get('open', 0)} "
             f"jobs={report.get('jobs', 0)} failed={report.get('failed', 0)} "
             f"review_failed={1 if app.cache.get('answer_review_failed') else 0} "
             f"review_blocked={1 if app.cache.get('answer_review_blocked') else 0}")
        offered = []
        for question in app.session.questions:
            ticked = question.status == "answered"
            offered_flag = question.status == "open" and (question.early_answer or question.not_checked)
            if ticked or offered_flag:
                offered.append(question.number)
        leftover = _file_count(home) + _file_count(clients)
        emit(f"COUNT home_files={leftover}")
        gates = {"off_topic": all(v == 0 for v in tally.values()), "home": leftover == 0}
        if expect:
            gates["expect"] = all(number in offered for number in expect)
        if nonblank is not None:
            target = next((q for q in app.session.questions if q.number == nonblank), None)
            gates["nonblank"] = bool(target and ((target.raw_best or 0) > 0 or target.answered_score > 0))
        gates["state"] = hashlib.sha256(path.read_bytes()).hexdigest() == before_hash
        for name, ok in gates.items():
            emit(f"GATE {name} {'PASS' if ok else 'FAIL'}")
        emit(f"DROPPED {_dropped}")
        usage = app.jev.usage() if app.jev else {}
        emit(f"USAGE attempts={usage.get('attempts', _attempts)} requests={usage.get('requests', 0)} "
             f"failed={usage.get('failed', 0)} missing_usage={usage.get('missing_usage', 0)} "
             f"input_tokens={usage.get('input_tokens', 0)} est_usd={float(usage.get('estimated_cost_usd', 0)):.4f}")
        code = 0 if all(gates.values()) else 1
        emit(f"RESULT {'PASS' if code == 0 else 'FAIL'}")
    except ReplayAbort:
        code = 1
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
