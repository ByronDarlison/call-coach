"""Run the capture helper and a local whisper-server, and turn audio into transcript segments.

Each stream (call audio = Them, microphone = You) is buffered separately. A simple energy check finds
speech; a segment is finalized when the speaker pauses or the buffer reaches MAX_SECONDS. Finished segments
queue for transcription, so slow transcription never stops new audio being cut into segments. While someone
is still talking and nothing is queued, a partial transcription is shown so the page feels live.

Times use one monotonic clock since Start, including gaps in capture. Both streams use that clock,
so their times describe when someone spoke rather than when transcription finished.
"""

from __future__ import annotations

import asyncio
import collections
import io
import logging
import os
import re
import shutil
import socket
import struct
import sys
import time
import wave
from array import array
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

RATE = 16_000
SPEECH_RMS = (
    0.005  # tested on a quiet MacBook mic: speech 0.008 to 0.02, room noise about 0.002
)
MIN_SPEECH_SECONDS = 0.4  # shorter bursts are clicks and bumps, not words
PAUSE_SECONDS = 1.0
LEAD_IN_SECONDS = (
    1.0  # audio kept from before speech is detected, so soft starts are not cut
)
MAX_SECONDS = 12.0
PARTIAL_EVERY = 1.5
MAX_FRAME_SAMPLES = (
    RATE * 2
)  # the helper sends about 10 ms at a time; anything this big is a broken stream
STALL_SECONDS = 5.0  # both streams send frames continuously, even in silence
BACKLOG_WARN_SECONDS = 30.0
MAX_QUEUED_SECONDS = 120.0  # beyond this, speech is reported as not transcribed rather than held in memory
CAPTURE_READY_SECONDS = 10.0
CAPTURE_POLL_SECONDS = 0.1
SETTLE_SECONDS = 3.0  # prove sustained capture before ending an interruption
STEADY_FRAME_GAP = 1.0
RETRY_SECONDS = 0.5
MAX_RETRY_SECONDS = 5.0
ALERT_SECONDS = 10.0
HELPER_STOP_SECONDS = 1.0
DISPLAY_ASSERTION_RETRY_SECONDS = 1.0
WHISPER_READY_SECONDS = 60.0
SPEAKERS = {"S": "Them", "M": "You"}
LOG = logging.getLogger(__name__)

# Whisper turns faint noise into these. Real short replies ("Yes", "No", "Twelve") are kept.
NOISE_PHRASES = {"you", "thank you", "thanks for watching", "bye"}
# Labels Whisper writes for non-speech. Other bracketed text, such as "(about 20%)", is kept.
NON_SPEECH = re.compile(
    r"[\[(*]\s*(?:blank[ _]audio|music[^\])*]*|silence|laugh\w*|applause|inaudible|noise|background noise|"
    r"static|sigh\w*|cough\w*|typing|clicking|beep\w*|no speech|sound|indistinct\w*|crosstalk)\s*[\])*]",
    re.IGNORECASE,
)


@dataclass
class Segment:
    speaker: str
    text: str
    start: float
    end: float
    final: bool = True
    cut: bool = (
        False  # ended because the buffer was full, not because the speaker paused
    )
    failed: bool = False  # speech that could not be transcribed
    raw: str = ""
    gap: bool = False  # recording interruption, never speech
    gap_id: int | None = None  # stable across delivery retries within the call
    gap_seconds: float | None = None  # total missing audio, excluding captured bursts


OnSegment = Callable[[Segment], Awaitable[None]]
OnHealth = Callable[
    [str, str, str | None], Awaitable[None]
]  # component, state, message


def _rms(samples: array) -> float:
    if not samples:
        return 0.0
    return (sum(x * x for x in samples) / len(samples)) ** 0.5


def _pcm16(samples: array) -> bytes:
    return array(
        "h", (max(-32768, min(32767, int(x * 32767))) for x in samples)
    ).tobytes()


def _wav(samples: array) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(_pcm16(samples))
    return buf.getvalue()


def clean(text: str) -> str:
    text = NON_SPEECH.sub(" ", text)
    return " ".join(text.split()).strip(" -")


def is_noise(text: str, speech_seconds: float) -> bool:
    words = re.sub(r"[^\w\s]", "", text.lower()).strip()
    return speech_seconds < 0.8 and words in NOISE_PHRASES


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def devices_bin(config: dict, capture_bin: Path) -> Path:
    """A distinct executable identity for discovery, permission checks and diagnostics."""
    path = Path(config.get("devices_bin", capture_bin.with_name("cc-devices")))
    if path.resolve() == capture_bin.resolve() or not path.is_file():
        raise RuntimeError(
            f"Separate audio device helper missing or invalid at {path}; run scripts/install.sh"
        )
    return path


def call_clock() -> float:
    """Elapsed clock including system sleep where the OS provides one.

    Darwin's clock_gettime(3) documents CLOCK_MONOTONIC as advancing during sleep,
    unlike CLOCK_UPTIME_RAW (Python's mach_absolute_time-based monotonic clock).
    Linux supplies CLOCK_BOOTTIME for the same purpose.
    """
    if sys.platform == "darwin":
        return time.clock_gettime(time.CLOCK_MONOTONIC)
    boot_clock = getattr(time, "CLOCK_BOOTTIME", None)
    return (
        time.clock_gettime(boot_clock) if boot_clock is not None else time.monotonic()
    )


def recording_alert_bin(config: dict) -> Path:
    default = (
        Path(__file__).resolve().parent.parent
        / "bin"
        / "CCRecordingAlert.app"
        / "Contents"
        / "MacOS"
        / "CCRecordingAlert"
    )
    return Path(config.get("alert_bin", default))


def gap_duration(seconds: float) -> str:
    minutes, seconds = divmod(max(1, round(seconds)), 60)
    duration = f"{seconds} second{'s' if seconds != 1 else ''}"
    if minutes:
        duration = f"{minutes} minute{'s' if minutes != 1 else ''} and {duration}"
    return duration


@dataclass
class CaptureRun:
    """All reader and readiness state belongs to one helper process."""

    process: asyncio.subprocess.Process
    frames: dict[str, float] = field(default_factory=dict)
    first_frame: float | None = None
    steady_since: dict[str, float] = field(default_factory=dict)
    log: collections.deque[str] = field(
        default_factory=lambda: collections.deque(maxlen=40)
    )
    ready: bool = False
    mic_available: bool | None = None
    mic_returned: bool = False
    error: str | None = None
    reader: asyncio.Task | None = None
    logger: asyncio.Task | None = None

    @property
    def ended(self) -> bool:
        return (
            self.process.returncode is not None
            or bool(self.reader and self.reader.done())
            or bool(self.logger and self.logger.done())
        )


class StreamBuffer:
    def __init__(self, tag: str, debug_folder: str | None):
        self.tag = tag
        self.speaker = SPEAKERS[tag]
        self.samples = array("f")
        self.received = 0  # samples received on this stream since Start
        self.clock = 0.0  # seconds since Start (one clock for both streams) when the last frame arrived
        self.t0 = call_clock()
        self.pending: dict[
            int, tuple[float, float]
        ] = {}  # segment id -> (start, seconds), queued or in flight
        self.next_id = 0
        self.problem: str | None = None
        self.has_speech = False
        self.last_speech = 0.0
        self.last_partial = 0.0
        self.last_frame = call_clock()
        self.speech_samples = 0
        self.queue: asyncio.Queue[tuple[int, array, float, float, bool, float]] = (
            asyncio.Queue()
        )
        self.queued_seconds = 0.0
        self.working = False
        self.utterance = (
            0  # bumped at each finalize so a late partial cannot overwrite a final line
        )
        self.recording: wave.Wave_write | None = None
        if debug_folder:  # written as the call goes, not held in memory
            path = (
                Path(debug_folder)
                / f"{time.strftime('%Y%m%d-%H%M%S')}-{self.speaker.lower()}.wav"
            )
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            self.recording = wave.open(os.fdopen(fd, "wb"), "wb")
            self.recording.setnchannels(1)
            self.recording.setsampwidth(2)
            self.recording.setframerate(RATE)

    @property
    def now_seconds(self) -> float:
        return self.clock

    def speech_start(self) -> float | None:
        """When the speech now being buffered began, or None."""
        return self.clock - len(self.samples) / RATE if self.has_speech else None

    def add(self, chunk: array, now: float) -> None:
        self.samples.extend(chunk)
        self.received += len(chunk)
        self.last_frame = now
        self.clock = now - self.t0
        if self.recording:
            try:
                self.recording.writeframes(_pcm16(chunk))
            except (
                OSError
            ) as exc:  # debug audio is optional: never let it stop the call
                self.problem = f"Debug audio stopped: {exc}"
                self.recording = None
        if _rms(chunk) >= SPEECH_RMS:
            self.has_speech = True
            self.last_speech = now
            self.speech_samples += len(chunk)
        lead_in = int(RATE * LEAD_IN_SECONDS)
        if not self.has_speech and len(self.samples) > 2 * lead_in:
            del self.samples[: len(self.samples) - lead_in]

    def take(self, cut: bool) -> tuple[float, float] | None:
        """Finalize what is buffered and queue it for transcription. Returns (start, end) of speech that
        could not be queued because transcription is too far behind."""
        samples, speech = self.samples, self.speech_samples / RATE
        end = self.now_seconds
        start = end - len(samples) / RATE
        self.samples, self.has_speech, self.speech_samples = array("f"), False, 0
        self.utterance += 1
        if speech < MIN_SPEECH_SECONDS:
            return None
        if self.queued_seconds + (end - start) > MAX_QUEUED_SECONDS:
            return (
                start,
                end,
            )  # bounded memory: report the gap instead of holding audio without limit
        seg_id = self.next_id
        self.next_id += 1
        self.pending[seg_id] = (start, end - start)
        self.queue.put_nowait((seg_id, samples, start, end, cut, speech))
        self.queued_seconds += end - start
        return None

    def pending_start(self) -> float | None:
        """The earliest start of speech on this stream not yet turned into text."""
        starts = [start for start, _ in self.pending.values()]
        buffered = self.speech_start()
        if buffered is not None:
            starts.append(buffered)
        return min(starts) if starts else None


class Pipeline:
    def __init__(
        self,
        capture_bin: Path,
        model: Path,
        on_segment: OnSegment,
        on_health: OnHealth,
        whisper_port: int | None = None,
        mic_id: str | None = None,
        app_id: str | None = None,
        use_mic: bool = True,
        prompt: str | None = None,
        alert_bin: Path | None = None,
        started_at: float | None = None,
    ):
        self.capture_bin = capture_bin
        self.model = model
        self.on_segment = on_segment
        self.on_health = on_health
        self.port = whisper_port or free_port()
        self.mic_id = mic_id
        self.app_id = app_id
        self.use_mic = use_mic
        self.prompt = prompt or None
        self.alert_bin = alert_bin
        self.t0 = started_at if started_at is not None else call_clock()
        self.run: CaptureRun | None = None
        self.capture_watch: asyncio.Task | None = None
        self.stop_requested = asyncio.Event()
        self.display_close = asyncio.Event()
        self.display_task: asyncio.Task | None = None
        self.gap_start: float | None = None
        self.pending_gap: Segment | None = None
        self.next_gap_id = 0
        self.gap_group_seconds = 0.0
        self.gap_group_count = 0
        self.outage_started: float | None = None
        self.outage_missed = 0.0
        self.retry_delay = RETRY_SECONDS
        self.retry_at: float | None = None
        self.recovery_message: str | None = None
        self.restoring_mic = False
        self.stop_at: float | None = None
        self.alert_close = asyncio.Event()
        self.alert_task: asyncio.Task | None = None
        self.wanted = {"S", "M"} if use_mic else {"S"}
        self.whisper: asyncio.subprocess.Process | None = None
        self.whisper_log: collections.deque[str] = collections.deque(maxlen=40)
        debug = os.environ.get("CALL_COACH_DEBUG_AUDIO")
        if debug:
            Path(debug).mkdir(parents=True, exist_ok=True, mode=0o700)
        self.debug_folder = debug
        self.buffers = {tag: StreamBuffer(tag, debug) for tag in SPEAKERS}
        self.tasks: list[asyncio.Task] = []
        self.workers: list[asyncio.Task] = []
        self.partials: set[asyncio.Task] = set()
        self.problems: list[str] = []
        self.client = httpx.AsyncClient(timeout=30)
        self.stopping = False

    # ---------- start ----------

    async def start(self) -> None:
        """Start whisper-server and the capture helper, and return only once both are working."""
        try:
            caffeinate = os.environ.get("CALL_COACH_CAFFEINATE_BIN")
            if sys.platform == "darwin" or caffeinate:
                ready = asyncio.Event()
                self.display_task = asyncio.create_task(
                    self._hold_display_awake(caffeinate or "/usr/bin/caffeinate", ready)
                )
                await ready.wait()
            await self._start_whisper()
            if self.stopping:
                return
            for buf in self.buffers.values():
                buf.t0 = buf.last_frame = self.t0
            run = await self._spawn_capture()
            await self._wait_capture(run)
        except BaseException:
            await self.stop(drain=False)
            raise
        if not self.stopping:
            self.capture_watch = asyncio.create_task(self._watch_capture(run))
            self.tasks += [
                asyncio.create_task(self._segment_loop()),
                asyncio.create_task(self._watch()),
            ]
        self.workers = [
            asyncio.create_task(self._worker(buf)) for buf in self.buffers.values()
        ]

    async def _hold_display_awake(self, executable: str, ready: asyncio.Event) -> None:
        """Hold one display assertion independently of capture, until capture has stopped."""
        # -d prevents idle display sleep without waking the screen. -w also releases the
        # assertion if the service exits without being able to run its Stop cleanup.
        command = [executable, "-d", "-w", str(os.getpid())]
        closed = asyncio.create_task(self.display_close.wait())
        try:
            while not self.display_close.is_set():
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *command,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    ready.set()
                    exited = asyncio.create_task(proc.wait())
                    try:
                        await asyncio.wait(
                            (closed, exited), return_when=asyncio.FIRST_COMPLETED
                        )
                        if not self.display_close.is_set():
                            LOG.warning(
                                "Display-sleep assertion exited with status %s; retrying",
                                proc.returncode,
                            )
                    finally:
                        if proc.returncode is None:
                            try:
                                proc.terminate()
                            except ProcessLookupError:
                                pass
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(exited), HELPER_STOP_SECONDS
                            )
                        except asyncio.TimeoutError:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            await exited
                except OSError as exc:
                    LOG.warning("Could not hold display-sleep assertion: %s", exc)
                except Exception:
                    LOG.exception("Could not hold display-sleep assertion")
                finally:
                    ready.set()
                await asyncio.wait((closed,), timeout=DISPLAY_ASSERTION_RETRY_SECONDS)
        finally:
            ready.set()
            closed.cancel()
            await asyncio.gather(closed, return_exceptions=True)

    async def _release_display_assertion(self) -> None:
        self.display_close.set()
        if self.display_task:
            await asyncio.shield(self.display_task)
            self.display_task = None

    def whisper_command(self, whisper_bin: str) -> list[str]:
        """whisper-server arguments. --prompt is the installed server's initial prompt, used as a
        vocabulary hint. --carry-initial-prompt keeps that hint for later segments of the same call.
        -p is processors, not the prompt, so it is never used for terms."""
        command = [
            whisper_bin,
            "-m",
            str(self.model),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "-nt",
            "-l",
            "en",
        ]
        if self.prompt:
            command += ["--prompt", self.prompt, "--carry-initial-prompt"]
        return command

    async def _start_whisper(self) -> None:
        whisper_bin = shutil.which("whisper-server")
        if not whisper_bin:
            raise RuntimeError(
                "whisper-server not found; install it with: brew install whisper-cpp"
            )
        if not self.model.exists():
            raise RuntimeError(
                f"Whisper model missing at {self.model}; run scripts/install.sh"
            )
        if port_in_use(self.port):
            raise RuntimeError(
                f"Port {self.port} for whisper-server is already in use by another program."
            )
        self.whisper = await asyncio.create_subprocess_exec(
            *self.whisper_command(whisper_bin),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self.tasks.append(
            asyncio.create_task(self._drain_log(self.whisper.stderr, self.whisper_log))
        )
        deadline = time.monotonic() + WHISPER_READY_SECONDS
        while True:
            if self.whisper.returncode is not None:
                raise RuntimeError(
                    "whisper-server stopped while starting: "
                    + self._tail(self.whisper_log)
                )
            try:
                resp = await self.client.get(
                    f"http://127.0.0.1:{self.port}/health", timeout=2
                )
                if resp.status_code == 200 and resp.json().get("status") == "ok":
                    break
            except (httpx.HTTPError, ValueError):
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(
                    "whisper-server did not become ready: "
                    + self._tail(self.whisper_log)
                )
            await asyncio.sleep(0.25)
        # Prove this process answers transcription requests, not just that something is listening.
        try:
            await asyncio.wait_for(
                self._transcribe(array("f", [0.0]) * (RATE // 2)),
                max(1.0, deadline - time.monotonic()),
            )
        except (asyncio.TimeoutError, httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(
                f"whisper-server is running but could not transcribe: {exc or 'timed out'}"
            )

    @property
    def capture(self) -> asyncio.subprocess.Process | None:
        return self.run.process if self.run else None

    async def _spawn_capture(self, *, retry: bool = False) -> CaptureRun:
        args = []
        if self.mic_id:
            args += ["--mic", self.mic_id]
        if self.app_id:
            args += ["--app", self.app_id]
        if not self.use_mic:
            args += ["--no-mic"]
        elif retry:
            args += ["--allow-missing-mic"]
        if not self.capture_bin.exists():
            raise RuntimeError(
                f"Audio helper missing at {self.capture_bin}; run scripts/install.sh"
            )
        # Stop waits for the supervisor to leave this method before cleaning up the process.
        proc = await asyncio.create_subprocess_exec(
            str(self.capture_bin),
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        run = self.run = CaptureRun(proc)
        run.logger = asyncio.create_task(self._read_capture_log(run))
        run.reader = asyncio.create_task(self._read_capture(run))
        return run

    async def _pause(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop_requested.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def _missing(self, run: CaptureRun) -> set[str]:
        now = call_clock()
        missing = {
            tag
            for tag in self.wanted
            if now
            - run.frames.get(
                tag, run.first_frame if run.first_frame is not None else float("-inf")
            )
            > STALL_SECONDS
        }
        return missing

    @staticmethod
    def _names(tags: set[str]) -> str:
        return " and ".join(
            name
            for tag, name in (("S", "the call audio"), ("M", "the microphone"))
            if tag in tags
        )

    async def _wait_capture(self, run: CaptureRun, *, retry: bool = False) -> set[str]:
        """Wait for real frames in this process. A retry can keep a surviving stream recording."""
        deadline = call_clock() + CAPTURE_READY_SECONDS
        while not self.stopping:
            if run.error:
                raise RuntimeError(run.error)
            if run.ended:
                # The permission error may still be in the stderr pipe.
                if run.logger:
                    await asyncio.wait((run.logger,), timeout=CAPTURE_POLL_SECONDS)
                raise RuntimeError(
                    run.error or "The audio helper stopped: " + self._tail(run.log)
                )
            missing = self._missing(run)
            if (run.ready and not missing and self.wanted <= run.frames.keys()) or (
                retry
                and bool(self.wanted.intersection(run.frames))
                and missing != self.wanted
            ):
                return missing
            if call_clock() >= deadline:
                if not run.ready:
                    raise RuntimeError(
                        "The audio helper did not start within 10 seconds. "
                        + self._tail(run.log)
                    )
                missing |= self.wanted - run.frames.keys()
                raise RuntimeError(
                    f"No audio arrived from {self._names(missing)}. Check the microphone choice, or run "
                    "`call-coach doctor`."
                )
            await self._pause(CAPTURE_POLL_SECONDS)
        return self.wanted.copy()

    @staticmethod
    def _tail(log: collections.deque[str]) -> str:
        return " | ".join(list(log)[-3:]) or "(no output)"

    async def _drain_log(self, stream, log: collections.deque[str]) -> None:
        async for raw in stream:
            log.append(raw.decode(errors="replace").strip()[:300])

    async def _read_capture_log(self, run: CaptureRun) -> None:
        assert run.process.stderr
        async for raw in run.process.stderr:
            line = raw.decode(errors="replace").strip()[:300]
            run.log.append(line)
            print(line, flush=True)
            if line.endswith("capturing"):
                run.ready = True
            elif line.endswith("microphone unavailable"):
                run.mic_available = False
                run.mic_returned = False
            elif line.endswith("microphone available"):
                run.mic_returned = run.mic_available is False
                run.mic_available = True
            elif "could not start" in line:
                run.error = permission_help(line)

    async def _read_capture(self, run: CaptureRun) -> None:
        assert run.process.stdout
        reader = run.process.stdout
        try:
            while True:
                header = await reader.readexactly(5)
                tag = chr(header[0])
                (count,) = struct.unpack("<I", header[1:])
                if tag not in self.wanted or not 0 < count <= MAX_FRAME_SAMPLES:
                    run.error = "The audio helper sent data Call Coach cannot read."
                    return
                payload = await reader.readexactly(count * 4)
                now = call_clock()
                chunk = array("f")
                chunk.frombytes(payload)
                frame_start = now - count / RATE
                previous = run.frames.get(tag)
                last_any = max(run.frames.values(), default=frame_start)
                # After sleep a still-running helper can deliver a frame before the watchdog
                # gets scheduled. Preserve the old buffer's times and record the real loss.
                if (
                    run.first_frame is not None
                    and frame_start - last_any > STALL_SECONDS
                ):
                    if self.gap_start is None:
                        self.gap_start = last_any
                    run.frames.clear()
                    run.steady_since.clear()
                    run.first_frame = frame_start
                    run.frames[tag] = (
                        now  # prevent another watchdog restart of this resumed helper
                    )
                    previous = None
                    await self._flush_buffers()
                    await self._announce_outage()
                    await self._finish_gap(frame_start)
                elif run.first_frame is None:
                    if self.stopping:
                        continue  # Stop won the race with a new generation's first frame.
                    run.first_frame = frame_start
                    await self._finish_gap(frame_start)
                elif previous is not None and frame_start - previous > STALL_SECONDS:
                    # The other stream stayed live. Do not stretch old samples across the silent interval.
                    await self._flush_buffer(self.buffers[tag])
                if previous is None or now - previous > min(
                    STALL_SECONDS, STEADY_FRAME_GAP
                ):
                    run.steady_since[tag] = frame_start
                run.frames[tag] = now
                self.buffers[tag].add(chunk, now)
        except asyncio.IncompleteReadError:
            pass

    async def _close_capture(self, run: CaptureRun) -> None:
        """Drain only this process, then reap it before another process can use its path."""
        proc = run.process
        readers = [task for task in (run.reader, run.logger) if task is not None]
        draining = bool(run.reader and run.reader.done() and proc.stdout)
        if draining and proc.stdout:
            readers.append(asyncio.create_task(proc.stdout.read()))
        if proc.stdin:
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), HELPER_STOP_SECONDS)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            if not draining and run.reader and run.reader.done() and proc.stdout:
                readers.append(asyncio.create_task(proc.stdout.read()))
            await proc.wait()
        if readers:
            _, pending = await asyncio.wait(readers, timeout=HELPER_STOP_SECONDS)
            for task in pending:
                task.cancel()
            for task in readers:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    self.problems.append(f"Reading audio failed: {exc}")
                    LOG.warning("Reading audio failed: %s", exc)
        if self.run is run:
            self.run = None

    async def _send_health(
        self, component: str, state: str, message: str | None
    ) -> bool:
        try:
            await self.on_health(component, state, message)
        except Exception:
            LOG.exception("Could not report %s health", component)
            return False
        return True

    async def _send_segment(self, segment: Segment) -> None:
        """Keep speech workers alive if a callback fails. Gap delivery has its own retry contract."""
        try:
            await self.on_segment(segment)
        except Exception as exc:
            LOG.exception("Could not deliver a transcript segment")
            self.problems.append(f"A transcript segment callback failed: {exc}")

    def _end_gap_group(self) -> None:
        self.pending_gap = None
        self.gap_group_seconds = 0.0
        self.gap_group_count = 0

    def _take_buffer(self, buf: StreamBuffer, cut: bool) -> tuple[float, float] | None:
        # A burst too short for transcription can share a gap marker with later losses.
        # Once there is speech to queue (or mark failed), any later gap needs its own marker.
        if buf.speech_samples >= RATE * MIN_SPEECH_SECONDS:
            self._end_gap_group()
        return buf.take(cut=cut)

    async def _flush_buffer(self, buf: StreamBuffer) -> None:
        dropped = self._take_buffer(buf, cut=False)
        if dropped:
            await self._send_segment(Segment(buf.speaker, "", *dropped, failed=True))
        # Invalidate any partial text already on screen, even if too short to transcribe.
        await self._send_segment(
            Segment(buf.speaker, "", buf.now_seconds, buf.now_seconds, final=False)
        )

    async def _flush_buffers(self) -> None:
        for buf in self.buffers.values():
            await self._flush_buffer(buf)

    async def _record_loss(self, run: CaptureRun) -> None:
        await self._close_capture(run)
        if self.gap_start is None:
            self.gap_start = max(run.frames.values(), default=call_clock())
        await self._flush_buffers()

    async def _finish_gap(self, end: float, *, stopped: bool = False) -> None:
        if self.gap_start is None:
            return
        start = self.gap_start
        end = max(start, end)
        missed = end - start
        total = self.gap_group_seconds + missed
        duration = gap_duration(total)
        text = f"[Recording was off for about {duration}"
        if self.gap_group_count:
            text += " across repeated interruptions"
        text += " when the call stopped]" if stopped else "]"
        if self.pending_gap is None:
            self.next_gap_id += 1
            self.pending_gap = Segment(
                "Recording",
                text,
                start - self.t0,
                end - self.t0,
                gap=True,
                gap_id=self.next_gap_id,
                gap_seconds=total,
            )
        else:
            self.pending_gap.text = text
            self.pending_gap.end = end - self.t0
            self.pending_gap.gap_seconds = total
        # Keep the marker until its callback acknowledges it, and then keep its identity while
        # no new transcribable speech separates the gaps. Its span may include captured silence,
        # but duration counts only the missing intervals. A retry replaces the same marker.
        await self.on_segment(self.pending_gap)
        self.gap_group_seconds = total
        self.gap_group_count += 1
        self.outage_missed += missed
        self.gap_start = None

    async def _alert(self, lost: float, clock: str, close: asyncio.Event) -> None:
        """One alert per interruption. Hide exits the helper, so it stays hidden until the next one."""
        while not (close.is_set() or self.stopping):
            now = call_clock()
            run = self.run
            last = (
                max(run.frames.values(), default=float("-inf"))
                if run
                else float("-inf")
            )
            quiet = (
                run is None
                or run.ended
                or now - last > min(STALL_SECONDS, STEADY_FRAME_GAP)
            )
            if now >= lost + ALERT_SECONDS and quiet:
                break
            try:
                await asyncio.wait_for(close.wait(), CAPTURE_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
        if close.is_set() or self.stopping:
            return
        if self.alert_bin is None:
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                str(self.alert_bin),
                clock,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            LOG.warning("Recording alert could not open: %s", exc)
            return
        closed = asyncio.create_task(close.wait())
        exited = asyncio.create_task(proc.wait())
        try:
            await asyncio.wait((closed, exited), return_when=asyncio.FIRST_COMPLETED)
            if proc.returncode is not None and proc.returncode != 0:
                LOG.warning("Recording alert exited with status %s", proc.returncode)
        finally:
            closed.cancel()
            if proc.stdin:
                proc.stdin.close()
            try:
                await asyncio.wait_for(asyncio.shield(exited), HELPER_STOP_SECONDS)
            except asyncio.TimeoutError:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                await exited

    async def _close_alert(self) -> None:
        self.alert_close.set()
        task, self.alert_task = self.alert_task, None
        if task:
            try:
                await task
            except Exception:
                LOG.exception("Recording alert failed")

    def _missing_message(self, missing: set[str]) -> str:
        return f"No audio from {self._names(missing)} for over {int(STALL_SECONDS)} seconds."

    async def _report_capture(self, missing: set[str]) -> None:
        message = self.recovery_message or ""
        if missing:
            message = f"{self._missing_message(missing)} {message}".strip()
        await self.on_health(
            "capture", "degraded" if missing else "ok", message or None
        )

    def _settled(self, run: CaptureRun, missing: set[str]) -> bool:
        now = call_clock()
        return not run.ended and any(
            tag not in missing
            and last - run.steady_since.get(tag, last) >= SETTLE_SECONDS
            and now - last <= min(STALL_SECONDS, STEADY_FRAME_GAP)
            for tag, last in run.frames.items()
        )

    async def _recording_back(self, missing: set[str]) -> None:
        if self.outage_started is None:
            return
        if not self.restoring_mic or self.outage_missed >= STALL_SECONDS:
            duration = gap_duration(self.outage_missed)
            verb = "was" if duration == "1 second" else "were"
            self.recovery_message = (
                f"Recording is back. About {duration} {verb} missed."
            )
        self.restoring_mic = False
        self.outage_started = None
        self.outage_missed = 0.0
        self.retry_delay, self.retry_at = RETRY_SECONDS, None
        self._end_gap_group()
        await self._close_alert()
        if not self.stopping:
            await self._report_capture(missing)

    def _schedule_retry(self) -> None:
        # Carry one backoff deadline across startup failures, short-lived helpers and callback
        # failures. Only sustained frames reset it; a failure cannot schedule a second delay.
        if self.retry_at is None:
            self.retry_at = call_clock() + self.retry_delay
            self.retry_delay = min(MAX_RETRY_SECONDS, self.retry_delay * 2)

    async def _wait_retry(self) -> None:
        if self.retry_at is not None:
            await self._pause(max(0.0, self.retry_at - call_clock()))
            self.retry_at = None

    async def _announce_outage(self) -> None:
        if self.gap_start is None:
            self.gap_start = call_clock()
        lost = self.gap_start
        if self.outage_started is None:
            await self._close_alert()
            self.outage_started = lost
            self.outage_missed = 0.0
            self.alert_close = asyncio.Event()
            clock = time.strftime(
                "%H:%M", time.localtime(time.time() - (call_clock() - lost))
            )
            self.alert_task = asyncio.create_task(
                self._alert(lost, clock, self.alert_close)
            )
        else:
            clock = time.strftime(
                "%H:%M",
                time.localtime(time.time() - (call_clock() - self.outage_started)),
            )
        # A broken page callback must not prevent the next recording attempt.
        await self._send_health(
            "capture", "restarting", f"Recording stopped at {clock}. Restarting…"
        )

    async def _recover_capture(
        self, old: CaptureRun | None
    ) -> tuple[CaptureRun, set[str]] | None:
        continuing = self.outage_started is not None
        if old is not None:
            await self._record_loss(old)
        else:
            # A prior cleanup may have failed after reaping the process but before flushing its buffers.
            await self._flush_buffers()
        if self.stopping:
            return None
        await self._announce_outage()
        if continuing:
            self._schedule_retry()
        await self._wait_retry()
        while not self.stopping:
            try:
                run = await self._spawn_capture(retry=True)
                missing = await self._wait_capture(run, retry=True)
            except (RuntimeError, OSError) as exc:
                LOG.warning("Recording restart failed: %s", exc)
                if self.run:
                    await self._record_loss(self.run)
                self._schedule_retry()
                await self._wait_retry()
                continue
            if self.stopping:
                break
            # An unheard stream gets its grace period, but this attempt has already tried to
            # restore it. Do not restart repeatedly if it never delivers its first frame.
            return run, missing | (self.wanted - run.frames.keys())
        return None

    async def _watch_capture(self, run: CaptureRun) -> None:
        """Own capture restarts for the lifetime of the call. Never cancel during process creation."""
        suppressed: set[str] = set()
        reported: set[str] | None = set()
        while not self.stopping:
            try:
                current = self.run
                missing = self._missing(current) if current else self.wanted.copy()
                if current:
                    suppressed &= missing | (self.wanted - current.frames.keys())
                    if current.mic_available is False:
                        # Keep call audio running while the physical microphone is absent.
                        suppressed.add("M")
                if (
                    current is None
                    or current.ended
                    or current.error
                    or current.mic_returned
                    or missing == self.wanted
                    or missing - suppressed
                ):
                    if (
                        current
                        and current.mic_returned
                        and not current.ended
                        and "S" not in missing
                        and self.outage_started is None
                    ):
                        self.restoring_mic = True
                    recovered = await self._recover_capture(current)
                    if recovered is None:
                        return
                    current, suppressed = recovered
                    reported = None
                    missing = self._missing(current)
                if self.outage_started is not None:
                    if self._settled(current, missing):
                        reported = None
                        await self._recording_back(missing)
                        reported = missing
                elif missing != reported:
                    await self._report_capture(missing)
                    reported = missing
                if self.outage_started is None:
                    self.retry_at, self.retry_delay = None, RETRY_SECONDS
                # EOF wakes this immediately, while the timeout detects a living but frozen process.
                assert current.reader
                await asyncio.wait((current.reader,), timeout=CAPTURE_POLL_SECONDS)
            except Exception:
                # A failed callback or an unexpected startup/reader fault must never abandon the call.
                LOG.exception("Recording supervisor failed; retrying")
                self._schedule_retry()
                assert self.retry_at is not None
                await self._pause(max(0.0, self.retry_at - call_clock()))

    # ---------- during the call ----------

    def audio_seconds(self) -> float:
        """Elapsed seconds on the shared call clock, including recording gaps."""
        return max(0.0, call_clock() - self.t0)

    def pending_start(self, speaker: str) -> float | None:
        """The earliest start of this speaker's speech not yet turned into text, or None."""
        return next(
            b for b in self.buffers.values() if b.speaker == speaker
        ).pending_start()

    def speaking(self, speaker: str) -> bool:
        """True while this speaker has speech being buffered or waiting to be transcribed."""
        buf = next(b for b in self.buffers.values() if b.speaker == speaker)
        return buf.has_speech or buf.queued_seconds > 0

    async def _watch(self) -> None:
        """Report a transcription process that dies or falls behind."""
        reported: dict[str, tuple[str, str | None]] = {}

        async def report(component: str, state: str, message: str | None) -> None:
            if reported.get(component) != (state, message) and await self._send_health(
                component, state, message
            ):
                reported[component] = (state, message)

        while not self.stopping:
            await asyncio.sleep(1)
            if self.stopping:
                return
            if self.whisper and self.whisper.returncode is not None:
                await report(
                    "whisper",
                    "failed",
                    "Transcription stopped: " + self._tail(self.whisper_log),
                )
                continue
            behind = max(buf.queued_seconds for buf in self.buffers.values())
            if behind > BACKLOG_WARN_SECONDS:
                await report(
                    "whisper",
                    "degraded",
                    f"Transcription is {int(behind)} seconds behind.",
                )
            elif reported.get("whisper", ("ok",))[0] != "failed":
                await report("whisper", "ok", None)

    async def _segment_loop(self) -> None:
        while not self.stopping:
            await asyncio.sleep(0.25)
            now = call_clock()
            for buf in self.buffers.values():
                if not buf.has_speech:
                    continue
                seconds = len(buf.samples) / RATE
                dropped = None
                if now - buf.last_speech >= PAUSE_SECONDS:
                    dropped = self._take_buffer(buf, cut=False)
                elif seconds >= MAX_SECONDS:
                    dropped = self._take_buffer(buf, cut=True)
                elif (
                    not buf.working
                    and buf.queue.empty()
                    and now - buf.last_partial >= PARTIAL_EVERY
                    and seconds >= 1.0
                    and buf.speech_samples >= RATE * MIN_SPEECH_SECONDS
                ):
                    buf.last_partial = now
                    task = asyncio.create_task(
                        self._partial(buf, array("f", buf.samples), buf.utterance)
                    )
                    self.partials.add(task)
                    task.add_done_callback(self.partials.discard)
                if dropped:
                    await self._send_health(
                        "whisper",
                        "failed",
                        "Transcription has fallen more than two minutes "
                        "behind; new speech is being skipped. Press Stop, then Start.",
                    )
                    await self._send_segment(
                        Segment(buf.speaker, "", dropped[0], dropped[1], failed=True)
                    )

    async def _partial(self, buf: StreamBuffer, samples: array, utterance: int) -> None:
        if buf.working:
            return
        buf.working = True
        try:
            text = clean(await self._transcribe(samples))
        except (httpx.HTTPError, ValueError, RuntimeError):
            return
        finally:
            buf.working = False
        if utterance == buf.utterance and text and not self.stopping:
            end = buf.now_seconds
            await self._send_segment(
                Segment(buf.speaker, text, end - len(samples) / RATE, end, final=False)
            )

    async def _worker(self, buf: StreamBuffer) -> None:
        while True:
            seg_id, samples, start, end, cut, speech = await buf.queue.get()
            while buf.working:  # let a partial in flight finish first
                await asyncio.sleep(0.05)
            buf.working = True
            finished = False  # a cancelled segment stays pending, so Stop can record it as not transcribed
            try:
                raw, failed = "", False
                for attempt in range(2):
                    try:
                        raw = await self._transcribe(samples)
                        break
                    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                        if attempt:
                            failed = True
                            await self._send_health(
                                "whisper",
                                "degraded",
                                f"A segment could not be transcribed: {exc}",
                            )
                text = clean(raw)
                if text and is_noise(text, speech):
                    text = ""
                if text or failed:
                    await self._send_segment(
                        Segment(
                            buf.speaker,
                            text,
                            start,
                            end,
                            cut=cut,
                            failed=failed,
                            raw=raw,
                        )
                    )
                finished = True
            finally:
                buf.working = False
                if finished:
                    buf.queued_seconds = max(0.0, buf.queued_seconds - (end - start))
                    buf.pending.pop(seg_id, None)
                buf.queue.task_done()

    async def _transcribe(self, samples: array) -> str:
        resp = await self.client.post(
            f"http://127.0.0.1:{self.port}/inference",
            files={"file": ("audio.wav", _wav(samples), "audio/wav")},
            data={"response_format": "json", "temperature": "0.0"},
        )
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise ValueError("whisper-server replied without text")
        return body["text"]

    # ---------- stop ----------

    def request_stop(self) -> None:
        if self.stop_at is None:
            self.stop_at = call_clock()
        self.stopping = True
        self.stop_requested.set()
        self.alert_close.set()

    async def stop(self, drain: bool = True, drain_seconds: float = 30.0) -> list[str]:
        """Stop capture, transcribe what was already heard, then stop transcription. Returns problems."""
        self.request_stop()
        problems: list[str] = []
        try:
            if self.capture_watch:
                await self.capture_watch
            await self._close_alert()
            if self.run:
                run = self.run
                if (
                    drain
                    and (run.ended or self._missing(run) == self.wanted)
                    and self.gap_start is None
                ):
                    await self._record_loss(run)
                else:
                    await self._close_capture(run)
            await self._release_display_assertion()
            if drain:
                for attempt in range(3):
                    try:
                        await self._finish_gap(
                            self.stop_at if self.stop_at is not None else call_clock(),
                            stopped=True,
                        )
                        break
                    except Exception:
                        LOG.exception("Could not record the final recording gap")
                        if attempt == 2:
                            problems.append(
                                "The recording gap could not be added to the transcript."
                            )
                        else:
                            await asyncio.sleep(RETRY_SECONDS)
            for task in list(self.partials):
                task.cancel()
            if drain and self.workers:
                for buf in self.buffers.values():
                    if buf.has_speech:
                        dropped = self._take_buffer(buf, cut=False)
                        if dropped:
                            await self._send_segment(
                                Segment(
                                    buf.speaker, "", dropped[0], dropped[1], failed=True
                                )
                            )
                try:
                    await asyncio.wait_for(
                        asyncio.gather(
                            *(b.queue.join() for b in self.buffers.values())
                        ),
                        drain_seconds,
                    )
                except asyncio.TimeoutError:
                    for task in self.workers:
                        task.cancel()
                    await asyncio.gather(*self.workers, return_exceptions=True)
                    left = [
                        (b.speaker, start, seconds)
                        for b in self.buffers.values()
                        for start, seconds in b.pending.values()
                    ]  # queued and in flight
                    for b in self.buffers.values():
                        b.pending.clear()
                    for speaker, start, seconds in sorted(left, key=lambda x: x[1]):
                        await self._send_segment(
                            Segment(speaker, "", start, start + seconds, failed=True)
                        )
                    problems.append(
                        f"{len(left)} piece(s) of speech ({sum(x[2] for x in left):.0f} s) were not "
                        f"transcribed before Stop timed out; they are marked in the transcript."
                    )
        except Exception as exc:
            problems.append(f"Stopping audio hit a problem: {exc}")
        finally:
            for task in self.tasks + self.workers + list(self.partials):
                task.cancel()
            await asyncio.gather(
                *self.tasks, *self.workers, *self.partials, return_exceptions=True
            )
            problems += self.problems
            problems += [b.problem for b in self.buffers.values() if b.problem]
            try:
                await self._close_alert()
                if self.run:
                    await self._close_capture(self.run)
            finally:
                await self._release_display_assertion()
            for proc in (self.whisper,):
                if proc and proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), 5)
                    except ProcessLookupError:
                        pass
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
            for buf in self.buffers.values():
                if buf.recording:
                    try:
                        buf.recording.close()
                    except OSError as exc:
                        problems.append(f"Debug audio not saved: {exc}")
            await self.client.aclose()
        return problems


def permission_help(line: str) -> str:
    """Turn the helper's start failure into what the owner should do."""
    reason = line.split("could not start:")[-1].strip()
    if "no display found" in reason:
        return (
            "The Mac's screen is off or disconnected. Call audio can only be recorded "
            "while a screen is on. Turn it on and press Start again."
        )
    if "microphone is not connected" in reason:
        return "The chosen microphone is not connected. Connect it, or choose another microphone before pressing Start."
    if "is not running" in reason:
        return (
            f"Could not capture the call audio: {reason}. Open that app, or choose All system sound, "
            f"then press Start again."
        )
    host = os.environ.get("TERM_PROGRAM") or "the app that started Call Coach"
    names = {
        "Apple_Terminal": "Terminal",
        "iTerm.app": "iTerm",
        "vscode": "Visual Studio Code",
    }
    host = names.get(host, host)
    return (
        f"Could not start audio capture ({reason}). macOS may not "
        f"have given Screen & System Audio Recording permission to {host}. Open System Settings > Privacy "
        f"& Security > Screen & System Audio Recording, turn on {host}, quit and reopen it, then start "
        f"Call Coach again. Run `call-coach doctor` to check."
    )
