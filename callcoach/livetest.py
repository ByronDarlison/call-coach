"""call-coach live-test: a spoken invented call against the copy already running on this Mac.

The command is only a client. It does not start a server. With no options, questions go out through
`say` on BlackHole 2ch, which is also the microphone, and the speaker helper plays answers into
BlackHole 16ch. Speaker volume stays as it is. `--audible` uses the named speakers, the named
microphone and the system default output, and it raises and restores that speaker volume. Tests
replace the service, the helper and say; nothing here opens a port.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from . import cli, security, store

if TYPE_CHECKING:
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
    from mcp.shared.message import SessionMessage

BUNDLE = "com.darlison.callcoach.testspeaker"
STEP_LIMIT = 40.0
RUN_LIMIT = 300.0
APPEAR_LIMIT = 20.0
POLL = 0.5
VOLUME_TOLERANCE = 0.02
CALL_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
SPEAKER_LINE = re.compile(r"^\*\*(You|Them)\*\*")
SILENT_DEVICE = "BlackHole 2ch"
ANSWER_DEVICE = "BlackHole 16ch"
AUDIBLE_SPEAKERS = "Mac mini Speakers"
AUDIBLE_MIC = "MX Brio"
AUDIBLE_VOLUME = 0.85
INSTALL = {
    SILENT_DEVICE: "brew install --cask blackhole-2ch",
    ANSWER_DEVICE: "brew install --cask blackhole-16ch",
}

# Visible Ask next badges, the same words the page shows.
HINTS = {
    "ai": "Picked by AI",
    "jev": "They're already on this",
    "early": "May already be answered",
    "back": "Back to an earlier question",
    "order": "Next in order",
    "closing_wait": "Closing comes after the reminder",
}

QUESTIONS = """\
# Practice checklist

## Opening
1. What is the one result you want from this meeting?
2. Which step moved your work forward since last time?
3. What will you finish before we meet again?
"""

QUESTION_LINES = (
    "What is the one result you want from this meeting?",
    "Which step moved your work forward since last time?",
    "What will you finish before we meet again?",
)

ANSWERS = (
    "The one result I want from this meeting is a written plan.",
    "The step that moved my work forward was writing the plan down.",
    "I will finish the written plan before we meet again.",
)

# Six turns: question, answer, question, answer, question, answer.
TURNS = (
    ("You", 1),
    ("Them", 1),
    ("You", 2),
    ("Them", 2),
    ("You", 3),
    ("Them", 3),
)


class Unreachable(Exception):
    pass


class ToolFailed(Exception):
    pass


class ForeignCall(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


class SoundFailed(Exception):
    pass


def missing_device_line(name: str) -> str | None:
    install = INSTALL.get(name)
    if install is None:
        return None
    return f"{name} is missing. Install it with {install}, then restart the Mac's sound service."


def speakers_from(text: str) -> list[str]:
    found = []
    for line in text.splitlines():
        match = SPEAKER_LINE.match(line.strip())
        if match:
            found.append(match.group(1))
    return found


def ask_of(snap: dict) -> str:
    nxt = snap.get("next")
    if not isinstance(nxt, dict) or nxt.get("key") is None:
        return "none"
    key = str(nxt.get("key"))
    return key if key.isdigit() else "none"


def hint_of(snap: dict) -> str:
    nxt = snap.get("next")
    if not isinstance(nxt, dict):
        return "none"
    if nxt.get("key") is None and nxt.get("by") != "closing_wait":
        return "none"
    return HINTS.get(str(nxt.get("by")), "Next in order")


def tick_list(snap: dict) -> list[int]:
    numbers = []
    for item in snap.get("questions") or []:
        if not isinstance(item, dict):
            continue
        if item.get("answered") or item.get("status") == "answered":
            number = item.get("number")
            if number is None:
                continue
            try:
                numbers.append(int(number))
            except (TypeError, ValueError):
                continue
    return sorted(set(numbers))


def question_row(snap: dict, number: int) -> dict | None:
    for item in snap.get("questions") or []:
        if isinstance(item, dict) and (
            item.get("number") == number or item.get("key") == str(number)
        ):
            return item
    return None


def heard_once(speakers: list[str], before: int, expected: str) -> bool:
    new = speakers[before:]
    return len(new) == 1 and new[0] == expected


def heard_label(speakers: list[str], before: int) -> str:
    new = speakers[before:]
    if len(new) == 1 and new[0] in ("You", "Them"):
        return new[0]
    if new and new[0] in ("You", "Them"):
        return new[0]
    return "missing"


def step_line(
    number: int,
    expected: str,
    heard: str,
    ticks: list[int],
    hint: str | None,
    ask: str | None,
    ok: bool,
) -> str:
    tick_text = ",".join(str(n) for n in ticks) if ticks else "none"
    mark = "PASS" if ok else "FAIL"
    return (
        f"STEP {number}/6 speaker={expected} heard={heard} ticks={tick_text} "
        f"hint={hint} ask-next={ask} {mark}"
    )


def pick_mic(mics: list, name: str) -> dict | None:
    rows = [mic for mic in mics if isinstance(mic, dict) and mic.get("name")]
    for mic in rows:
        if mic.get("name") == name:
            return mic
    folded = name.casefold()
    for mic in rows:
        if str(mic.get("name")).casefold() == folded:
            return mic
    for mic in rows:
        if folded in str(mic.get("name")).casefold():
            return mic
    return None


def _say_device(listing: str, name: str) -> str | None:
    folded = name.casefold()
    partial = None
    for line in listing.splitlines():
        if folded not in line.casefold():
            continue
        numbers = [
            token
            for token in line.replace("(", " ").replace(")", " ").split()
            if token.isdigit()
        ]
        if not numbers:
            continue
        if name in line:
            return numbers[0]
        partial = partial or numbers[0]
    return partial


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _folder_is_ours(folder: Path, questions: Path) -> bool:
    for name in ("results.json", "state.json"):
        path = folder / name
        if not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = record.get("questions_path") if isinstance(record, dict) else None
        try:
            if raw and Path(str(raw)).resolve() == questions:
                return True
        except OSError:
            continue
    return False


def _scrub_improvements(call_id: str) -> bool:
    """Drop this call id from the shared findings log. Other calls stay."""
    path = store.SUPPORT / "improvements.json"
    if not path.is_file():
        return True
    try:
        log = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(log, dict):
        return False
    changed = False
    for entry in log.values():
        occurrences = entry.get("occurrences") if isinstance(entry, dict) else None
        if isinstance(occurrences, dict) and call_id in occurrences:
            occurrences.pop(call_id, None)
            changed = True
    if changed:
        store.write_atomic(path, json.dumps(log, ensure_ascii=False, indent=2))
    try:
        again = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(again, dict):
        return False
    for entry in again.values():
        occurrences = entry.get("occurrences") if isinstance(entry, dict) else None
        if isinstance(occurrences, dict) and call_id in occurrences:
            return False
    return True


def remove_marked_call(call_id: str, questions: Path, saved: list) -> bool:
    """Remove one saved call. store.py can add an index entry and cannot remove one, so this rewrites
    calls.json with the existing atomic replace and deletes only that call's folder."""
    if not CALL_ID.fullmatch(call_id):
        return False
    questions = questions.resolve()
    root = questions.parent
    try:
        calls = store.read_index()
    except OSError:
        calls = []
    kept = []
    dropped = False
    for entry in calls:
        if not isinstance(entry, dict) or entry.get("id") != call_id:
            kept.append(entry)
            continue
        raw = entry.get("questions") or ""
        try:
            owned = bool(raw) and Path(str(raw)).resolve().is_relative_to(
                root.resolve()
            )
        except (OSError, ValueError):
            owned = False
        if owned:
            dropped = True
            continue
        kept.append(entry)
    if dropped:
        store.write_atomic(store.CALLS_INDEX, json.dumps(kept, indent=1))
    try:
        folder = store.call_dir(call_id)
    except ValueError:
        return False
    if folder.exists() and (dropped or _folder_is_ours(folder, questions)):
        shutil.rmtree(folder)
    for item in saved:
        try:
            path = Path(str(item))
        except TypeError:
            continue
        if path.is_file() and _inside(path, root) and path.resolve() != questions:
            path.unlink()
    if not _scrub_improvements(call_id):
        return False
    try:
        still = any(
            isinstance(entry, dict) and entry.get("id") == call_id
            for entry in store.read_index()
        )
    except OSError:
        return False
    return dropped and not still and not folder.exists()


def unwrap_tool(result) -> object:
    texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
    if result.isError:
        raise ToolFailed()
    if result.structuredContent is not None:
        payload = result.structuredContent
    elif len(texts) == 1 and texts[0][:1] in "[{":
        payload = json.loads(texts[0])
    else:
        payload = "\n".join(texts)
    if isinstance(payload, dict) and set(payload) == {"result"}:
        payload = payload["result"]
    return payload


class PageClient:
    """Page routes. The cookie is derived at call time and never printed."""

    def request(
        self, method: str, path: str, body: dict | None = None
    ) -> tuple[int, dict]:
        port = os.environ.get("CALL_COACH_PORT", "4800")
        url = f"http://127.0.0.1:{port}{path}"
        token = security.token("owner")
        headers = {
            "Cookie": f"{security.COOKIE}={security.page_cookie(token)}",
            "X-Call-Coach": "1",
            "Origin": f"http://127.0.0.1:{port}",
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
        except (urllib.error.URLError, TimeoutError, OSError):
            raise Unreachable()
        if not raw:
            return status, {}
        try:
            parsed = json.loads(raw.decode())
        except ValueError:
            parsed = {}
        return status, parsed if isinstance(parsed, dict) else {}


class ToolClient:
    """One MCP session, the same streamable HTTP client call-coach-cli uses."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.ready = False
        self.ctx: (
            AbstractAsyncContextManager[
                tuple[
                    MemoryObjectReceiveStream[SessionMessage | Exception],
                    MemoryObjectSendStream[SessionMessage],
                    Callable[[], str | None],
                ]
            ]
            | None
        ) = None
        self.session_cm: ClientSession | None = None
        self.session: ClientSession | None = None

    def call(self, name: str, arguments: dict) -> object:
        wait = {"stop_call": 170, "start_call": 100}.get(name, 40)
        future = asyncio.run_coroutine_threadsafe(
            self._call(name, arguments), self.loop
        )
        try:
            return future.result(wait)
        except (Unreachable, ToolFailed):
            raise
        except Exception as exc:
            if cli._connection_error(exc):
                raise Unreachable() from None
            raise ToolFailed() from None

    async def _call(self, name: str, arguments: dict) -> object:
        if not self.ready:
            await self._open()
        result = await cast(ClientSession, self.session).call_tool(name, arguments)
        return unwrap_tool(result)

    async def _open(self) -> None:
        headers = {"Authorization": f"Bearer {security.token('owner')}"}
        self.ctx = streamablehttp_client(
            cli.URL, headers=headers, timeout=30, sse_read_timeout=210
        )
        read, write, _ = await self.ctx.__aenter__()
        self.session_cm = ClientSession(
            read, write, read_timeout_seconds=timedelta(seconds=180)
        )
        self.session = await self.session_cm.__aenter__()
        await self.session.initialize()
        self.ready = True

    def close(self) -> None:
        async def _close() -> None:
            if not self.ready:
                return
            await cast(ClientSession, self.session_cm).__aexit__(None, None, None)
            assert (
                self.ctx is not None
            )  # ready is set only after entering both contexts
            await self.ctx.__aexit__(None, None, None)

        try:
            asyncio.run_coroutine_threadsafe(_close(), self.loop).result(10)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


class ProductionService:
    def __init__(self) -> None:
        self.pages = PageClient()
        self.tools = ToolClient()

    def tool(self, name: str, arguments: dict | None = None):
        return self.tools.call(name, arguments or {})

    def page(self, method: str, path: str, body: dict | None = None):
        return self.pages.request(method, path, body)

    def close(self) -> None:
        self.tools.close()


class Say:
    def __init__(self) -> None:
        self._ids: dict[str, str] = {}

    def available(self, name: str) -> bool:
        return self._device(name) is not None

    def _device(self, name: str) -> str | None:
        if name in self._ids:
            return self._ids[name]
        try:
            proc = subprocess.run(
                ["say", "-a", "?"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        found = _say_device((proc.stdout or "") + "\n" + (proc.stderr or ""), name)
        if found:
            self._ids[name] = found
        return found

    def speak(self, text: str, device_name: str, voice: str) -> None:
        device = self._device(device_name)
        if not device:
            raise SoundFailed()
        subprocess.run(
            ["say", "-a", device, "-v", voice, text], check=True, timeout=120
        )

    def write(self, text: str, path: Path, voice: str) -> None:
        subprocess.run(
            ["say", "-o", str(path), "-v", voice, text], check=True, timeout=120
        )


class Speaker:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path(__file__).resolve().parent.parent
        self.app = self.root / "bin" / "CCSpeaker.app"
        self.exe = self.app / "Contents" / "MacOS" / "CCSpeaker"
        self.source = self.root / "capture" / "speaker.swift"
        self.plist = self.root / "capture" / "speaker-Info.plist"
        self.proc: subprocess.Popen | None = None

    def ensure(self) -> str | None:
        if self.exe.is_file():
            return None
        if shutil.which("swiftc") is None:
            return "The test speaker is not built and swiftc is not available."
        try:
            self.exe.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.plist, self.app / "Contents" / "Info.plist")
            result = subprocess.run(
                ["swiftc", "-O", "-o", str(self.exe), str(self.source)],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "The test speaker could not be built."
        if result.returncode != 0 or not self.exe.is_file():
            return "The test speaker could not be built."
        return None

    def _run(self, mode_args: list[str]) -> subprocess.CompletedProcess | None:
        if not self.exe.is_file():
            return None
        try:
            return subprocess.run(
                [str(self.exe), *mode_args],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def mic_in_use(self, name: str) -> str:
        proc = self._run(["mic-in-use", name])
        if proc is None or proc.returncode != 0:
            return "unknown"
        answer = proc.stdout.strip()
        return answer if answer in ("yes", "no", "missing", "unknown") else "unknown"

    def volume(self, name: str, new: float | None = None) -> float | None:
        mode_args = ["volume", name] if new is None else ["volume", name, f"{new:.4f}"]
        proc = self._run(mode_args)
        if proc is None or proc.returncode != 0:
            return None
        try:
            return float(proc.stdout.strip())
        except ValueError:
            return None

    def launch(self, folder: Path, device: str | None = None) -> None:
        command = [str(self.exe), "play", str(folder)]
        if device:
            command.append(device)
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def play(self, folder: Path, audio: Path) -> None:
        marker = folder / f"{time.time_ns()}.play"
        marker.write_text(str(audio) + "\n", encoding="utf-8")

    def quit(self, folder: Path | None) -> None:
        if folder is not None:
            try:
                (folder / "quit").write_text("quit\n", encoding="utf-8")
            except OSError:
                pass
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="call-coach live-test")
    parser.add_argument("--audible", action="store_true")
    parser.add_argument("--speakers", default=None)
    parser.add_argument("--mic", default=None)
    parser.add_argument("--volume", type=float, default=None)
    parser.add_argument("--you-voice", default="Samantha")
    parser.add_argument("--them-voice", default="Alex")
    opts = parser.parse_args(argv)
    if opts.volume is not None and (
        not math.isfinite(opts.volume) or not 0 <= opts.volume <= 1
    ):
        parser.error("volume must be from 0 to 1")
    for label, value in (
        ("speakers", opts.speakers),
        ("mic", opts.mic),
        ("you-voice", opts.you_voice),
        ("them-voice", opts.them_voice),
    ):
        if value is None:
            continue
        if not str(value).strip() or any(ch in str(value) for ch in "\n\r"):
            parser.error(f"{label} needs a plain name")
    if opts.audible:
        if opts.speakers is None:
            opts.speakers = AUDIBLE_SPEAKERS
        if opts.mic is None:
            opts.mic = AUDIBLE_MIC
        if opts.volume is None:
            opts.volume = AUDIBLE_VOLUME
        opts.answer_device = None
        opts.adjust_volume = True
    else:
        # An old argument list must not point the test at the room speakers.
        opts.speakers = SILENT_DEVICE
        opts.mic = SILENT_DEVICE
        opts.answer_device = ANSWER_DEVICE
        opts.adjust_volume = False
    return opts


def busy(session: dict) -> bool:
    if session.get("running") is True:
        return True
    return session.get("state") in {"starting", "listening", "stopping", "save_failed"}


class LiveRun:
    def __init__(self, opts, service, speaker, say, clock, sleep, out) -> None:
        self.opts = opts
        self.service = service
        self.speaker = speaker
        self.say = say
        self.clock = clock
        self.sleep = sleep
        self.out = out
        self.t0 = 0.0
        self.refused: str | None = None
        self.reason = ""
        self.preflight = False
        self.mutated = False
        self.restored = True
        self.removed = True
        self.foreign = False
        self.steps_ok = False
        self.did_cleanup = False
        self.launched = False
        self.own_id: str | None = None
        self.step = 0
        self.scratch: Path | None = None
        self.questions: Path | None = None
        self.original: dict | None = None
        self.baseline: list[str] = []
        self.last: tuple[dict, list[str]] | None = None
        self.code = 1

    def emit(self, line: str) -> None:
        print(line, file=self.out)

    def refuse(self, message: str) -> None:
        self.refused = message

    def tool(self, name: str, arguments: dict):
        return self.service.tool(name, arguments)

    def page(self, method: str, path: str, body: dict | None = None):
        return self.service.page(method, path, body)

    def read_raw(self) -> tuple[dict, list[str]]:
        snap = self.tool("get_session", {})
        if not isinstance(snap, dict):
            raise ToolFailed()
        if not self.own_id:
            return snap, []
        try:
            text = self.tool("get_transcript", {})
        except ToolFailed:
            text = ""
        if not isinstance(text, str):
            text = ""
        return snap, speakers_from(text)

    def same_questions(self, file) -> bool:
        if not file or self.questions is None:
            return True
        try:
            return Path(str(file)).resolve() == self.questions.resolve()
        except OSError:
            return False

    def read(self) -> tuple[dict, list[str]]:
        snap, speakers = self.read_raw()
        if self.own_id and snap.get("call_id") != self.own_id:
            raise ForeignCall(f"step {self.step} a different call appeared")
        if self.own_id and not self.same_questions(snap.get("file")):
            raise ForeignCall(f"step {self.step} a different call appeared")
        return snap, speakers

    def poll(self, pred) -> tuple[dict, list[str]] | None:
        deadline = min(self.clock() + STEP_LIMIT, self.t0 + RUN_LIMIT)
        self.last = None
        while self.clock() < deadline:
            snap, speakers = self.read()
            self.last = (snap, speakers)
            if pred(snap, speakers):
                return snap, speakers
            self.sleep(POLL)
        return None

    def wait_visible(self) -> bool:
        deadline = min(self.clock() + APPEAR_LIMIT, self.t0 + RUN_LIMIT)
        while self.clock() < deadline:
            status, devices = self.page("GET", "/api/devices")
            apps = devices.get("apps") if isinstance(devices, dict) else None
            if status == 200 and any(
                isinstance(item, dict) and item.get("id") == BUNDLE
                for item in apps or []
            ):
                return True
            self.sleep(POLL)
        return False

    def fail_step(self, number: int, expected: str, reason: str) -> None:
        snap, speakers = self.last if self.last else ({}, [])
        self.emit(
            step_line(
                number,
                expected,
                heard_label(speakers, len(self.baseline)),
                tick_list(snap),
                hint_of(snap),
                ask_of(snap),
                False,
            )
        )
        self.reason = f"step {number} {reason}"

    def adopt_failed_start(self) -> None:
        try:
            snap, _ = self.read_raw()
        except (ToolFailed, Unreachable):
            return
        if (
            snap.get("state") == "failed"
            and snap.get("call_id")
            and self.same_questions(snap.get("file"))
        ):
            self.own_id = str(snap["call_id"])
            self.removed = False

    def cleanup_call(self) -> None:
        self.did_cleanup = True
        if not self.own_id or self.questions is None:
            return
        snap, _ = self.read_raw()
        if snap.get("call_id") != self.own_id or not self.same_questions(
            snap.get("file")
        ):
            self.foreign = True
            self.reason = self.reason or f"step {self.step} a different call appeared"
            return
        saved: list = []
        if snap.get("running") is True or snap.get("state") in {
            "listening",
            "starting",
            "stopping",
            "save_failed",
        }:
            result = self.tool("stop_call", {})
            if not isinstance(result, dict) or result.get("call_id") != self.own_id:
                self.foreign = True
                self.reason = self.reason or "a different call appeared"
                return
            if isinstance(result.get("saved"), list):
                saved = result["saved"]
        self.removed = remove_marked_call(self.own_id, self.questions, saved)

    def restore(self) -> bool:
        if not self.original:
            return False
        status, body = self.page(
            "POST",
            "/api/device",
            {"mic": self.original["mic"], "app": self.original["app"]},
        )
        if status != 200 or (isinstance(body, dict) and body.get("ok") is False):
            return False
        saved = self.original.get("volume")
        if saved is not None:
            got = self.speaker.volume(self.opts.speakers, saved)
            if got is None or abs(got - float(saved)) > VOLUME_TOLERANCE:
                return False
        status, devices = self.page("GET", "/api/devices")
        if status != 200 or not isinstance(devices, dict):
            return False
        return (
            devices.get("mic") == self.original["mic"]
            and devices.get("app") == self.original["app"]
        )

    def drive(self) -> None:
        self.t0 = self.clock()
        session = self.tool("get_session", {})
        if not isinstance(session, dict):
            self.refuse("Call Coach is not reachable.")
            return
        if busy(session):
            self.refuse("Call Coach is not idle.")
            return
        status, _ = self.page("POST", "/api/dev-line", {})
        if status in (401, 403):
            self.refuse("Call Coach rejected the page sign-in.")
            return
        if status != 404:
            self.refuse("Call Coach is in test mode.")
            return
        problem = self.speaker.ensure()
        if problem:
            self.refuse(problem)
            return
        status, devices = self.page("GET", "/api/devices")
        if status != 200 or not isinstance(devices, dict) or not devices.get("ok"):
            self.refuse("Call Coach did not list audio devices.")
            return
        mic = pick_mic(devices.get("mics") or [], self.opts.mic)
        if not mic or not mic.get("id"):
            self.refuse(
                missing_device_line(self.opts.mic)
                or "The chosen microphone is not connected."
            )
            return
        used = self.speaker.mic_in_use(self.opts.mic)
        if used == "yes":
            self.refuse("The chosen microphone is in use.")
            return
        if used != "no":
            self.refuse("The microphone check failed.")
            return
        apps = devices.get("apps") or []
        if any(isinstance(item, dict) and item.get("id") == BUNDLE for item in apps):
            self.refuse("The test speaker is already running.")
            return
        if not self.say.available(self.opts.speakers):
            self.refuse(
                missing_device_line(self.opts.speakers)
                or "The chosen speakers were not found."
            )
            return
        if self.opts.answer_device and not self.say.available(self.opts.answer_device):
            self.refuse(
                missing_device_line(self.opts.answer_device)
                or "The chosen speakers were not found."
            )
            return
        volume = None
        if self.opts.adjust_volume:
            volume = self.speaker.volume(self.opts.speakers)
            if volume is None:
                self.refuse("The chosen speakers were not found.")
                return
        self.original = {
            "mic": devices.get("mic"),
            "app": devices.get("app"),
            "volume": volume,
        }
        self.scratch = Path(tempfile.mkdtemp(prefix="call-coach-live-"))
        self.questions = self.scratch / "questions.md"
        self.questions.write_text(QUESTIONS, encoding="utf-8")
        try:
            self.speaker.launch(self.scratch, self.opts.answer_device)
        except Exception:
            self.refuse("The test speaker could not be started.")
            return
        self.launched = True
        if not self.wait_visible():
            self.refuse("The test speaker did not appear.")
            return
        self.emit("PREFLIGHT PASS")
        self.preflight = True
        self.mutated = True
        self.restored = False
        status, body = self.page(
            "POST", "/api/device", {"mic": mic["id"], "app": BUNDLE}
        )
        if status != 200 or (isinstance(body, dict) and body.get("ok") is False):
            self.reason = "the microphone or app choice could not be set"
            return
        if self.opts.adjust_volume:
            heard = self.speaker.volume(self.opts.speakers, self.opts.volume)
            if heard is None or abs(heard - self.opts.volume) > VOLUME_TOLERANCE:
                self.reason = "the speaker volume could not be set"
                return
        for index, text in enumerate(ANSWERS, start=1):
            self.say.write(
                text, self.scratch / f"answer-{index}.aiff", self.opts.them_voice
            )
        try:
            self.tool("load_questions_file", {"path": str(self.questions)})
        except ToolFailed:
            self.reason = "the questions could not be loaded"
            return
        try:
            started = self.tool("start_call", {})
        except ToolFailed:
            self.reason = "start failed"
            self.adopt_failed_start()
            return
        if not isinstance(started, dict) or not started.get("call_id"):
            self.reason = "start failed"
            self.adopt_failed_start()
            return
        self.own_id = str(started["call_id"])
        self.removed = False
        for number, (expected, question) in enumerate(TURNS, start=1):
            self.step = number
            if self.clock() - self.t0 >= RUN_LIMIT:
                self.reason = "the run exceeded five minutes"
                return
            if expected == "You":
                before = self.poll(
                    lambda snap, _speakers, q=question: ask_of(snap) == str(q)
                )
                if before is None:
                    why = (
                        "the run exceeded five minutes"
                        if self.clock() - self.t0 >= RUN_LIMIT
                        else f"ask-next was not {question}"
                    )
                    if self.clock() - self.t0 >= RUN_LIMIT:
                        self.reason = "the run exceeded five minutes"
                        self.fail_step(
                            number, expected, "the run exceeded five minutes"
                        )
                    else:
                        self.fail_step(number, expected, why)
                    return
                shown_ask = ask_of(before[0])
                shown_hint = hint_of(before[0])
                try:
                    self.say.speak(
                        QUESTION_LINES[question - 1],
                        self.opts.speakers,
                        self.opts.you_voice,
                    )
                except AssertionError:
                    raise
                except Exception:
                    self.reason = f"step {number} sound could not be played"
                    return
                before_count = len(self.baseline)

                def question_ready(snap, speakers, count=before_count, q=question):
                    return (
                        heard_once(speakers, count, "You")
                        and bool(
                            question_row(snap, q) and question_row(snap, q).get("asked")
                        )
                        and (
                            ask_of(snap) == "none"
                            if q >= 3
                            else ask_of(snap) == str(q + 1)
                        )
                    )

                after = self.poll(question_ready)
            else:
                shown_ask = None
                shown_hint = None
                try:
                    self.speaker.play(
                        self.scratch, self.scratch / f"answer-{question}.aiff"
                    )
                except AssertionError:
                    raise
                except Exception:
                    self.reason = f"step {number} sound could not be played"
                    return
                before_count = len(self.baseline)

                def answer_ready(snap, speakers, count=before_count, q=question):
                    return heard_once(speakers, count, "Them") and set(
                        tick_list(snap)
                    ) == set(range(1, q + 1))

                after = self.poll(answer_ready)
            if after is None:
                if self.clock() - self.t0 >= RUN_LIMIT:
                    self.reason = "the run exceeded five minutes"
                self.fail_step(number, expected, self.reason or "was not heard in time")
                return
            snap, speakers = after
            heard = heard_label(speakers, before_count)
            if expected == "Them":
                shown_ask = ask_of(snap)
                shown_hint = hint_of(snap)
            ok = heard_once(speakers, before_count, expected)
            if expected == "You":
                row = question_row(snap, question)
                ok = ok and bool(row and row.get("asked"))
                ok = ok and (
                    ask_of(snap) == "none"
                    if question >= 3
                    else ask_of(snap) == str(question + 1)
                )
            else:
                ok = ok and set(tick_list(snap)) == set(range(1, question + 1))
            self.emit(
                step_line(
                    number, expected, heard, tick_list(snap), shown_hint, shown_ask, ok
                )
            )
            self.baseline = list(speakers)
            if not ok:
                self.reason = f"step {number} did not match"
                return
        self.cleanup_call()
        self.steps_ok = self.removed and not self.foreign
        if not self.steps_ok and not self.reason:
            self.reason = "the test call was not removed"

    def finish(self) -> None:
        try:
            if self.own_id and not self.foreign and not self.did_cleanup:
                self.cleanup_call()
        except ForeignCall as exc:
            self.foreign = True
            self.reason = self.reason or exc.reason
        except (ToolFailed, Unreachable):
            self.reason = self.reason or "the test call could not be stopped"
            self.removed = False
        try:
            if self.mutated:
                self.restored = self.restore()
            else:
                self.restored = True
        except Exception:
            self.restored = False
        if self.launched:
            try:
                self.speaker.quit(self.scratch)
            except Exception:
                pass
        if self.scratch is not None and self.scratch.exists():
            shutil.rmtree(self.scratch, ignore_errors=True)
        if self.refused:
            self.emit(f"REFUSED: {self.refused}")
            self.code = 2
        elif self.steps_ok and self.restored and self.removed and not self.foreign:
            self.emit("LIVE TEST PASS")
            self.code = 0
        else:
            if self.steps_ok and not self.restored:
                reason = "settings did not restore"
            elif self.foreign:
                reason = self.reason or "a different call appeared"
            else:
                reason = self.reason or "the run failed"
            self.emit(f"LIVE TEST FAIL: {reason}")
            self.code = 1
        restored = "yes" if self.restored else "no"
        removed = "yes" if self.removed else "no"
        self.emit(f"settings restored {restored}; test call removed {removed}")

    def execute(self) -> int:
        try:
            self.drive()
        except ForeignCall as exc:
            self.foreign = True
            self.reason = exc.reason
        except Unreachable:
            if self.preflight:
                self.reason = self.reason or "Call Coach is not reachable."
            else:
                self.refused = self.refused or "Call Coach is not reachable."
        except ToolFailed:
            self.reason = self.reason or "Call Coach returned an error"
        except SoundFailed:
            self.reason = self.reason or "sound could not be played"
        except AssertionError:
            raise
        except Exception:
            self.reason = self.reason or "the run hit an unexpected error"
        self.finish()
        return self.code


def silence_library_logs() -> None:
    """Keep the live-test printout to the step lines. httpx logs every MCP call at INFO."""
    for name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)


def main(
    argv: list[str] | None = None,
    service=None,
    speaker=None,
    say=None,
    clock=None,
    sleep=None,
    out=None,
) -> int:
    silence_library_logs()
    opts = parse_args(sys.argv[2:] if argv is None else argv)
    own_service = service is None
    if service is None:
        service = ProductionService()
    if speaker is None:
        speaker = Speaker()
    if say is None:
        say = Say()
    try:
        return LiveRun(
            opts,
            service,
            speaker,
            say,
            clock or time.monotonic,
            sleep or time.sleep,
            out,
        ).execute()
    finally:
        if own_service:
            service.close()
