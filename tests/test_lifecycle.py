"""Start, listen, fail and stop with stand-ins for the audio helper and whisper-server (tests/fakes)."""

import asyncio
import json
import os
import re
import socket
import struct
import sys
import time
import unittest
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from callcoach import app, audio, doctor, score, security, store
from callcoach.jev import turns_json

FAKES = Path(__file__).parent / "fakes"
QUESTIONS = """# Lifecycle test

- When did you start?
- Who was first?
"""


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = dict(os.environ)
        self.timing = patch.multiple(
            audio,
            STALL_SECONDS=0.35,
            CAPTURE_READY_SECONDS=0.7,
            CAPTURE_POLL_SECONDS=0.02,
            RETRY_SECONDS=0.05,
            MAX_RETRY_SECONDS=0.15,
            ALERT_SECONDS=0.45,
            SETTLE_SECONDS=0.45,
            DISPLAY_ASSERTION_RETRY_SECONDS=0.2,
            create=True,
        )
        self.timing.start()
        self.addCleanup(self.timing.stop)
        os.environ["PATH"] = f"{FAKES}{os.pathsep}{os.environ['PATH']}"
        for key in (
            "FAKE_CAPTURE_MODE",
            "FAKE_WHISPER_MODE",
            "CALL_COACH_WHISPER_PORT",
            "CALL_COACH_NO_MIC",
        ):
            os.environ.pop(key, None)
        folder = Path(os.environ["CALL_COACH_HOME"]) / f"q-{self.id().split('.')[-1]}"
        folder.mkdir(parents=True, exist_ok=True)
        self.invocations = folder / "invocations.jsonl"
        self.alerts = folder / "alerts.log"
        self.counter = folder / "count"
        self.display_log = folder / "display.jsonl"
        for path in (self.invocations, self.alerts, self.counter, self.display_log):
            path.unlink(missing_ok=True)
        os.environ.update(
            FAKE_CAPTURE_LOG=str(self.invocations),
            FAKE_ALERT_LOG=str(self.alerts),
            FAKE_CAPTURE_COUNT=str(self.counter),
            FAKE_CAPTURE_DIE_AT="1.2",
            FAKE_CAFFEINATE_LOG=str(self.display_log),
        )
        self.questions = folder / "questions.md"
        self.questions.write_text(QUESTIONS)
        model = store.SUPPORT / "models" / "ggml-large-v3-turbo-q5_0.bin"
        model.parent.mkdir(parents=True, exist_ok=True)
        model.write_bytes(b"fake")
        app.session = app.Session()
        app.config.clear()
        app.config.update(
            {
                "capture_bin": str(FAKES / "cc-capture"),
                "alert_bin": str(FAKES / "recording-alert"),
                "jev": {"api_key_env": "CC_NO_SUCH_KEY"},
            }
        )
        app.jev = app.pipeline = None
        app.load_questions(self.questions)
        # Keep settings isolated even if other lifecycle tests have chosen a device.
        self.settings = patch.object(app, "SETTINGS", folder / "settings.json")
        self.settings.start()
        self.addCleanup(self.settings.stop)

    async def asyncTearDown(self):
        if app.session.running:
            await app.stop_session()
        os.environ.clear()
        os.environ.update(self.env)

    async def test_start_listens_only_once_audio_really_works_then_stop_saves(self):
        os.environ["FAKE_WHISPER_TEXT"] = " Hello there, this is a test."
        await app.start_session()
        self.assertEqual(app.session.state, "listening")
        self.assertEqual(app.session.health["jev"]["state"], "off")
        await asyncio.sleep(3.5)  # the fake speaks for 1.5 s, then pauses
        await app.stop_session()
        self.assertEqual(app.session.state, "saved")
        texts = [l["text"] for l in app.session.lines]
        self.assertIn("Hello there, this is a test.", texts)
        folder = store.call_dir(app.session.call_id)
        self.assertIn("Hello there", (folder / "transcript.md").read_text())
        self.assertTrue(Path(app.session.saved[0]).exists())
        self.assertEqual(store.read_index()[0]["id"], app.session.call_id)
        self.assertEqual(oct(folder.stat().st_mode & 0o777), "0o700")

    async def test_speech_still_buffered_at_stop_is_transcribed(self):
        os.environ["FAKE_SPEECH_SECONDS"] = "30"
        await app.start_session()
        await asyncio.sleep(2.0)  # mid-sentence: no pause yet
        await app.stop_session()
        self.assertTrue(any(l["speaker"] == "You" for l in app.session.lines))

    async def test_missing_screen_recording_permission_fails_clearly(self):
        os.environ["FAKE_CAPTURE_MODE"] = "deny"
        with self.assertRaises(RuntimeError) as caught:
            await app.start_session()
        self.assertIn("Screen & System Audio Recording", str(caught.exception))
        self.assertEqual(app.session.state, "failed")
        self.assertIsNone(app.pipeline)
        self.assertEqual(len(self.recordings()), 1)

    def plan(self, *modes):
        os.environ["FAKE_CAPTURE_PLAN"] = json.dumps(modes)

    def calls(self):
        return [json.loads(line) for line in self.invocations.read_text().splitlines()]

    def recordings(self):
        return [
            call for call in self.calls() if Path(call["path"]).name == "cc-capture"
        ]

    def alert_events(self):
        return self.alerts.read_text().splitlines() if self.alerts.exists() else []

    def display_events(self):
        if not self.display_log.exists():
            return []
        return [json.loads(line) for line in self.display_log.read_text().splitlines()]

    async def test_display_assertion_survives_capture_restart_and_ends_at_stop(self):
        self.plan("die", "ok")
        await app.start_session()
        await self.until(lambda: bool(self.display_events()))
        started = self.display_events()[0]
        self.assertEqual(started["event"], "start")
        self.assertEqual(started["args"], ["-d", "-w", str(os.getpid())])
        self.assertLess(started["time"], self.recordings()[0]["at"])
        await self.until(
            lambda: (
                len(self.recordings()) == 2
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        self.assertEqual(self.display_events(), [started])
        os.kill(started["pid"], 0)  # the original assertion is still alive
        assert app.pipeline is not None
        pipeline = app.pipeline
        close_capture = pipeline._close_capture
        during_close = []

        async def close_with_assertion(run):
            during_close.append(self.display_events())
            await close_capture(run)
            during_close.append(self.display_events())

        with patch.object(pipeline, "_close_capture", side_effect=close_with_assertion):
            await app.stop_session()
        self.assertEqual(during_close, [[started], [started]])
        self.assertEqual(app.session.state, "saved")
        self.assertEqual(
            [(e["event"], e["pid"]) for e in self.display_events()],
            [("start", started["pid"]), ("exit", started["pid"])],
        )
        with self.assertRaises(ProcessLookupError):
            os.kill(started["pid"], 0)

    async def test_display_assertion_is_released_on_failed_start(self):
        os.environ["FAKE_CAPTURE_MODE"] = "deny"
        with self.assertRaisesRegex(RuntimeError, "Screen & System Audio Recording"):
            await app.start_session()
        events = self.display_events()
        self.assertEqual([e["event"] for e in events], ["start", "exit"])
        self.assertEqual(events[0]["pid"], events[1]["pid"])
        with self.assertRaises(ProcessLookupError):
            os.kill(events[0]["pid"], 0)

    async def test_missing_display_assertion_command_does_not_break_call(self):
        with (
            patch.dict(
                os.environ,
                CALL_COACH_CAFFEINATE_BIN=str(self.display_log.with_suffix(".missing")),
            ),
            self.assertLogs("callcoach.audio", level="WARNING") as logs,
        ):
            await app.start_session()
            self.assertEqual(app.session.state, "listening")
            await app.stop_session()
        self.assertEqual(app.session.state, "saved")
        self.assertTrue(any("display-sleep assertion" in line for line in logs.output))

    async def test_display_assertion_restarts_with_delay_if_it_exits(self):
        os.environ["FAKE_CAFFEINATE_EXIT_ONCE"] = "1"
        await app.start_session()
        await self.until(lambda: len(self.display_events()) >= 3)
        first, exited, second = self.display_events()
        self.assertEqual(
            [e["event"] for e in (first, exited, second)], ["start", "exit", "start"]
        )
        self.assertGreaterEqual(
            second["time"] - exited["time"], audio.DISPLAY_ASSERTION_RETRY_SECONDS
        )
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertEqual(len(self.recordings()), 1)
        await app.stop_session()
        self.assertEqual(
            [(e["event"], e["pid"]) for e in self.display_events()[2:]],
            [("start", second["pid"]), ("exit", second["pid"])],
        )

    def test_no_display_error_explains_screen_is_off(self):
        self.assertEqual(
            audio.permission_help("cc-capture: could not start: no display found"),
            "The Mac's screen is off or disconnected. Call audio can only be recorded "
            "while a screen is on. Turn it on and press Start again.",
        )
        self.assertIn(
            "Screen & System Audio Recording",
            audio.permission_help("cc-capture: could not start: permission denied"),
        )

    async def until(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(
                    f"Timed out. Health: {app.session.health}; invocations: {self.calls()}"
                )
            await asyncio.sleep(0.02)

    async def test_recording_gap_messages_round_to_at_least_one_second(self):
        for seconds, duration in (
            (0.1, "1 second"),
            (0.5, "1 second"),
            (1.0, "1 second"),
            (2.0, "2 seconds"),
            (61.0, "1 minute and 1 second"),
        ):
            with self.subTest(seconds=seconds):
                segment, health = AsyncMock(), AsyncMock()
                pipeline = audio.Pipeline(
                    FAKES / "cc-capture",
                    Path("unused"),
                    segment,
                    health,
                    whisper_port=1,
                    use_mic=False,
                    started_at=100.0,
                )
                pipeline.gap_start = pipeline.outage_started = 101.0
                reader = asyncio.StreamReader()
                reader.feed_data(struct.pack("<cIf", b"S", 1, 0.0))
                reader.feed_eof()
                run = audio.CaptureRun(SimpleNamespace(stdout=reader))
                try:
                    with patch.object(
                        audio,
                        "call_clock",
                        return_value=101.0 + seconds + 1 / audio.RATE,
                    ):
                        await pipeline._read_capture(run)
                    await pipeline._recording_back(set())
                    verb = "was" if duration == "1 second" else "were"
                    health.assert_awaited_once_with(
                        "capture",
                        "ok",
                        f"Recording is back. About {duration} {verb} missed.",
                    )
                    segment.assert_awaited_once()
                    self.assertEqual(
                        segment.await_args.args[0].text,
                        f"[Recording was off for about {duration}]",
                    )
                finally:
                    await pipeline.client.aclose()

    async def test_capture_dying_mid_call_restarts_in_the_same_call_and_saves_gap(self):
        self.plan("die", "deny", "deny", "deny", "deny", "ok")
        os.environ["FAKE_WHISPER_TEXT"] = "A fictional sentence about apples."
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        call_id, whisper, workers = (
            app.session.call_id,
            pipeline.whisper,
            pipeline.workers,
        )
        app.session.questions[0].manual = True
        await self.until(lambda: app.session.health["capture"]["state"] == "restarting")
        self.assertEqual(
            (await app.get_session())["health"]["capture"]["state"], "restarting"
        )
        self.assertRegex(
            app.session.health["capture"]["message"],
            r"Recording stopped at \d\d:\d\d\. Restarting…",
        )
        await self.until(lambda: app.session.health["capture"]["state"] == "ok")
        self.assertRegex(
            app.session.health["capture"]["message"],
            r"Recording is back\. About (?:1 second was|(?:[2-9]|[1-9]\d+) seconds were) missed\.",
        )
        self.assertEqual((await app.get_session())["health"]["capture"]["state"], "ok")
        self.assertEqual(app.session.call_id, call_id)
        self.assertIs(app.pipeline, pipeline)
        self.assertIs(pipeline.whisper, whisper)
        self.assertIs(pipeline.workers, workers)
        self.assertTrue(app.session.questions[0].manual)
        await self.until(
            lambda: sum(line["speaker"] == "You" for line in app.session.lines) >= 2
        )
        await app.stop_session()
        self.assertEqual(app.session.state, "saved")
        lines = app.session.lines
        gaps = [line for line in lines if line.get("gap")]
        self.assertEqual(len(gaps), 1)
        gap = gaps[0]
        self.assertTrue(gap["reviewed"])
        self.assertFalse(app.usable(gap))
        self.assertFalse(gap.get("screened"))
        self.assertNotIn("Recording was off", turns_json(lines))
        before, after = lines[gap["id"] - 1], lines[gap["id"] + 1]
        self.assertEqual(before["speaker"], "You")
        self.assertEqual(after["speaker"], "You")
        self.assertLessEqual(before["end"], gap["start"] + 0.02)
        self.assertGreaterEqual(after["start"], gap["end"] - 0.05)
        self.assertGreater(after["start"], before["start"] + 1.0)
        self.assertEqual(score.talk_share_percent({"lines": lines}), 100)
        self.assertNotIn("Recording was off", score.transcript_text(lines))
        folder = store.call_dir(call_id)
        for name in ("transcript.md", "results.md", "results.json"):
            self.assertIn(gap["text"], (folder / name).read_text())
        self.assertEqual(
            len(
                {
                    tuple(arg for arg in call["args"] if arg != "--allow-missing-mic")
                    for call in self.recordings()
                }
            ),
            1,
        )

    async def test_frozen_helper_restarts(self):
        self.plan("stall", "ok")
        await app.start_session()
        assert app.pipeline is not None and app.pipeline.capture is not None
        old = app.pipeline.capture
        await self.until(
            lambda: (
                len(self.recordings()) >= 2
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        self.assertIsNotNone(old.returncode)
        self.assertIsNot(app.pipeline.capture, old)
        self.assertEqual(app.session.state, "listening")

    async def test_truncated_frame_is_discarded_on_restart(self):
        self.plan("truncated", "ok")
        await app.start_session()
        assert app.pipeline is not None
        await self.until(
            lambda: (
                len(self.recordings()) == 2
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        await self.until(
            lambda: sum(line["speaker"] == "You" for line in app.session.lines) >= 2
        )
        self.assertEqual(len(self.recordings()), 2)
        self.assertEqual(sum(bool(line.get("gap")) for line in app.session.lines), 1)

    async def test_retries_alert_hide_recovery_and_later_interruption(self):
        self.plan(
            "die", *(["deny"] * 6), "ok", *(["deny"] * 6), "ok", *(["deny"] * 6), "ok"
        )
        await app.start_session()
        assert app.pipeline is not None
        await self.until(lambda: app.session.health["capture"]["state"] == "restarting")
        await asyncio.sleep(0.12)
        self.assertEqual(self.alert_events(), [])
        await self.until(lambda: len(self.alert_events()) == 1)
        self.assertEqual(app.session.state, "listening")
        self.assertEqual(app.session.health["capture"]["state"], "restarting")
        await self.until(lambda: app.session.health["capture"]["state"] == "ok")
        self.assertEqual(self.alert_events()[1:], ["close"])
        assert app.pipeline.capture is not None
        app.pipeline.capture.terminate()
        await self.until(lambda: len(self.alert_events()) == 3)
        self.alerts.with_suffix(".hide").touch()
        await self.until(lambda: self.alert_events()[-1] == "hide")
        await self.until(lambda: app.session.health["capture"]["state"] == "ok")
        self.assertEqual(len(self.alert_events()), 4)
        assert app.pipeline.capture is not None
        app.pipeline.capture.terminate()
        await self.until(lambda: len(self.alert_events()) == 5)
        await self.until(lambda: app.session.health["capture"]["state"] == "ok")
        self.assertEqual(self.alert_events()[-1], "close")
        self.assertEqual(
            sum(event.startswith("open ") for event in self.alert_events()), 3
        )
        self.assertTrue(
            all(
                re.fullmatch(r"open \d\d:\d\d", event)
                for event in self.alert_events()[::2]
            )
        )

    async def test_stop_during_restart_waiting_for_readiness(self):
        self.plan("die", "unready")
        await app.start_session()
        assert app.pipeline is not None
        p = app.pipeline
        await self.until(lambda: len(self.recordings()) == 2 and p.capture is not None)
        helper = p.capture
        assert helper is not None
        start = time.monotonic()
        await app.stop_session()
        self.assertLess(time.monotonic() - start, 3)
        self.assertIsNotNone(helper.returncode)
        self.assertIsNone(p.capture)
        self.assertEqual(app.session.state, "saved")
        self.assertTrue(any(line["speaker"] == "You" for line in app.session.lines))
        folder = store.call_dir(app.session.call_id)
        for filename in ("transcript.md", "results.md", "results.json"):
            self.assertIn("when the call stopped]", (folder / filename).read_text())
        await asyncio.sleep(0.25)
        self.assertEqual(len(self.recordings()), 2)

    async def test_devices_and_authenticated_probe_never_spawn_during_call(self):
        guard = security.Guard(app.mcp.streamable_http_app(), 4800)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=guard), base_url="http://127.0.0.1:4800"
        ) as client:
            self.assertEqual((await client.get("/api/ping")).status_code, 401)
            client.cookies.set(security.COOKIE, security.page_cookie(security.token()))
            app.save_settings(app="test.call.app")
            initial = (await client.get("/api/devices")).json()
            self.assertEqual(initial["apps"][0]["name"], "Test call app")
            self.assertEqual(
                {Path(call["path"]).name for call in self.calls()}, {"cc-devices"}
            )
            await app.start_session()
            before = self.calls()
            for _ in range(3):  # page load, reload and menu focus use the same route
                devices = (await client.get("/api/devices")).json()
                self.assertIsNone(devices["mic"])
                self.assertTrue(devices["mics"][0]["default"])
                self.assertEqual(devices["mics"][0]["name"], "Test mic")
                self.assertEqual(devices["app"], "test.call.app")
                self.assertEqual(devices["apps"][0]["name"], "Test call app")
                self.assertEqual((await client.get("/api/ping")).status_code, 204)
            self.assertEqual(self.calls(), before)
            page = (await client.get("/")).text
            self.assertIn('fetch("/api/ping",', page)
            self.assertIn('$("mic").addEventListener("focus", loadDevices)', page)
            self.assertIn('$("app").addEventListener("focus", loadDevices)', page)
            self.assertIn('fetch("/api/devices")', page)
            app.config["devices_bin"] = str(FAKES / "missing")
            self.assertEqual((await client.get("/api/devices")).status_code, 200)
            self.assertEqual(self.calls(), before)
            await app.stop_session()
            unavailable = await client.get("/api/devices")
            self.assertEqual(unavailable.status_code, 503)
            self.assertIn("scripts/install.sh", unavailable.json()["error"])
            self.assertEqual(self.calls(), before)

    async def test_doctor_and_lists_use_a_separate_path_during_capture(self):
        app.save_settings(mic="mic-1", app="test.call.app")
        await app.start_session()
        assert app.pipeline is not None
        active = app.pipeline.capture
        initial = self.recordings()
        # Run the real diagnostic code against fakes, including its recording and permission check.
        # The five-second sample is compressed for this path test.
        real_listen = doctor.listen
        with patch.object(
            doctor,
            "listen",
            side_effect=lambda path, args: real_listen(path, args, seconds=0.15),
        ):
            await asyncio.gather(
                asyncio.to_thread(
                    doctor.run, app.config, FAKES / "cc-capture", app.load_settings()
                ),
                asyncio.to_thread(
                    doctor.run, app.config, FAKES / "cc-capture", app.load_settings()
                ),
                app.helper_json("--list-apps"),
            )
        self.assertEqual(self.recordings(), initial)
        self.assertIs(app.pipeline.capture, active)
        self.assertEqual(app.session.health["capture"]["state"], "ok")
        diagnostic_args = [
            call["args"]
            for call in self.calls()
            if Path(call["path"]).name == "cc-devices"
        ]
        self.assertEqual(diagnostic_args.count(["--check"]), 2)
        self.assertEqual(diagnostic_args.count(["--list-mics"]), 3)
        self.assertEqual(diagnostic_args.count(["--list-apps"]), 1)
        self.assertEqual(
            diagnostic_args.count(["--mic", "mic-1", "--app", "test.call.app"]), 2
        )

    async def test_stop_between_spawn_and_readiness(self):
        self.plan("die", "unready")
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        real_spawn = asyncio.create_subprocess_exec
        created, release = asyncio.Event(), asyncio.Event()
        spawned = []

        async def delayed_spawn(*args, **kwargs):
            process = await real_spawn(*args, **kwargs)
            if args[0] == str(FAKES / "cc-capture"):
                spawned.append(process)
                created.set()
                await release.wait()
            return process

        with patch.object(asyncio, "create_subprocess_exec", side_effect=delayed_spawn):
            try:
                await asyncio.wait_for(created.wait(), 4)
                await app.request_stop()
                self.assertTrue(pipeline.stopping)
            finally:
                release.set()
            await app.stop_session()
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].returncode)
        self.assertEqual(len(self.recordings()), 2)
        self.assertEqual(app.session.state, "saved")
        self.assertTrue(
            any(
                line.get("gap") and "when the call stopped" in line["text"]
                for line in app.session.lines
            )
        )

    async def test_capture_without_microphone_recovers_on_call_frames(self):
        self.plan("die", "ok")
        os.environ["CALL_COACH_NO_MIC"] = "1"
        await app.start_session()
        await self.until(
            lambda: (
                len(self.recordings()) == 2
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        self.assertTrue(all("--no-mic" in call["args"] for call in self.recordings()))

    def microphone_switch(self):
        mic = self.questions.parent / "mic-present"
        mic.touch()
        os.environ["FAKE_MIC_STATE"] = str(mic)
        return mic

    async def test_disconnected_mic_does_not_interrupt_call_audio_and_returns(self):
        app.save_settings(mic="mic-1")
        mic = self.microphone_switch()
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        process = pipeline.capture
        mic.unlink()
        await self.until(
            lambda: app.session.health["capture"]["state"] == "degraded", timeout=2
        )
        frames = pipeline.buffers["S"].received
        await asyncio.sleep(0.6)
        self.assertEqual(len(self.recordings()), 1)
        self.assertIs(pipeline.capture, process)
        self.assertGreater(pipeline.buffers["S"].received, frames)
        self.assertIn("No audio from the microphone", app.session.status)
        self.assertEqual(self.alert_events(), [])
        mic.touch()
        await self.until(
            lambda: (
                len(self.recordings()) == 2
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        self.assertEqual(self.recordings()[-1]["args"][:2], ["--mic", "mic-1"])
        self.assertNotIn("Recording is back.", app.session.status)

    async def test_default_mic_disconnect_that_ends_helper_keeps_call_audio(self):
        mic = self.microphone_switch()
        self.plan("disconnect_exits", "ok")
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        mic.unlink()
        await self.until(
            lambda: app.session.health["capture"]["state"] == "degraded", timeout=2
        )
        frames = pipeline.buffers["S"].received
        await asyncio.sleep(0.6)
        self.assertEqual(len(self.recordings()), 2)
        self.assertGreater(pipeline.buffers["S"].received, frames)
        self.assertTrue(all("--mic" not in call["args"] for call in self.recordings()))
        self.assertIn("--allow-missing-mic", self.recordings()[-1]["args"])
        mic.touch()
        await self.until(
            lambda: (
                len(self.recordings()) == 3
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        self.assertTrue(all("--mic" not in call["args"] for call in self.recordings()))

    async def test_remembered_missing_mic_uses_default_on_start_and_restart(self):
        app.save_settings(mic="absent-mic")
        self.plan("die", "ok")
        await app.start_session()
        self.assertIsNone(app.active_devices()["mic"])
        self.assertEqual(
            app.active_devices()["mics"],
            [{"id": "mic-1", "name": "Test mic", "default": True}],
        )
        await self.until(
            lambda: (
                len(self.recordings()) == 2
                and app.session.health["capture"]["state"] == "ok"
            )
        )
        self.assertTrue(all("--mic" not in call["args"] for call in self.recordings()))

    async def test_start_attempts_default_when_device_list_has_no_default(self):
        os.environ["FAKE_LIST_MICS"] = "[]"
        await app.start_session()
        self.assertEqual(app.session.state, "listening")
        self.assertIsNone(app.active_devices()["mic"])
        self.assertNotIn("--mic", self.recordings()[0]["args"])

    async def test_partial_recovery_closes_alert_and_second_stream_clears_warning(self):
        resume = self.questions.parent / "resume-mic"
        resume.unlink(missing_ok=True)
        os.environ["FAKE_MIC_RESUME"] = str(resume)
        self.plan("die", *(["deny"] * 6), "partial_then_both")
        await app.start_session()
        await self.until(lambda: len(self.alert_events()) == 1)
        await self.until(lambda: app.session.health["capture"]["state"] == "degraded")
        self.assertEqual(self.alert_events()[-1], "close")
        self.assertIn("No audio from the microphone", app.session.status)
        self.assertIn("Recording is back.", app.session.status)
        count = len(self.recordings())
        await asyncio.sleep(0.5)
        self.assertEqual(len(self.recordings()), count)
        resume.touch()
        await self.until(lambda: app.session.health["capture"]["state"] == "ok")
        self.assertIn("Recording is back.", app.session.status)
        self.assertNotIn("No audio from", app.session.status)
        self.assertEqual(len(self.recordings()), count)
        self.assertEqual(sum(bool(line.get("gap")) for line in app.session.lines), 1)

    async def test_late_second_stream_never_reports_a_missing_microphone(self):
        self.plan("die", "late_mic")
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        real_health = pipeline.on_health
        statuses = []

        async def record_health(component, state, message):
            if component == "capture":
                statuses.append((state, message))
            await real_health(component, state, message)

        with patch.object(pipeline, "on_health", side_effect=record_health):
            await self.until(
                lambda: (
                    len(self.recordings()) == 2
                    and app.session.health["capture"]["state"] == "ok"
                )
            )
            await asyncio.sleep(0.4)
        self.assertFalse(any(state == "degraded" for state, _ in statuses), statuses)
        self.assertIn("Recording is back.", app.session.status)
        self.assertNotIn("No audio", app.session.health["capture"]["message"])

    async def test_flapping_helpers_keep_one_interruption_backoff_and_alert(self):
        self.plan("die", *(["flap"] * 7), "ok")
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        real_health = pipeline.on_health
        states = []

        async def record_health(component, state, message):
            if component == "capture":
                states.append(state)
            await real_health(component, state, message)

        with patch.object(pipeline, "on_health", side_effect=record_health):
            await self.until(lambda: len(self.recordings()) >= 5)
            self.assertEqual(app.session.health["capture"]["state"], "restarting")
            self.assertEqual(len(self.alert_events()), 1)
            self.assertLessEqual(
                sum(bool(line.get("gap")) for line in app.session.lines), 1
            )
            await self.until(
                lambda: (
                    len(self.recordings()) == 9
                    and app.session.health["capture"]["state"] == "ok"
                )
            )
        self.assertEqual(states.count("ok"), 1)
        self.assertNotIn("degraded", states)
        self.assertEqual(self.alert_events()[1:], ["close"])
        times = [call["at"] for call in self.recordings()]
        # Later spawn spacing includes process lifetime and the capped backoff.
        self.assertGreater(min(b - a for a, b in pairwise(times[4:])), 0.25)
        await app.stop_session()
        gaps = [line for line in app.session.lines if line.get("gap")]
        self.assertEqual(len(gaps), 1)
        self.assertIn("across repeated interruptions", gaps[0]["text"])
        self.assertLess(gaps[0]["gap_seconds"], gaps[0]["end"] - gaps[0]["start"])
        self.assertIn(
            f"About {audio.gap_duration(gaps[0]['gap_seconds'])}",
            app.session.health["capture"]["message"],
        )

    async def test_flapping_speech_is_saved_without_gap_overlap(self):
        self.plan("die", "flap_speech", "flap_speech", "ok")
        os.environ["FAKE_WHISPER_TEXT"] = "Fictional speech in a burst."
        with patch.object(audio, "SETTLE_SECONDS", 0.95, create=True):
            await app.start_session()
            await self.until(
                lambda: (
                    len(self.recordings()) == 4
                    and app.session.health["capture"]["state"] == "ok"
                )
            )
            await asyncio.sleep(0.6)
            await app.stop_session()
        speech = [line for line in app.session.lines if line["speaker"] == "You"]
        gaps = [line for line in app.session.lines if line.get("gap")]
        self.assertGreaterEqual(len(speech), 4)
        self.assertEqual(len(gaps), 3)
        for gap in gaps:
            for turn in speech:
                self.assertFalse(
                    turn["start"] < gap["end"] - 0.05
                    and turn["end"] > gap["start"] + 0.05,
                    (turn, gap),
                )
        self.assertIn("Recording is back.", app.session.health["capture"]["message"])

    async def test_stop_during_settling_saves_speech_and_gap_once(self):
        self.plan("die", "ok")
        with patch.object(audio, "SETTLE_SECONDS", 3, create=True):
            await app.start_session()
            await self.until(
                lambda: (
                    len(self.recordings()) == 2
                    and bool(
                        app.pipeline and app.pipeline.run and app.pipeline.run.frames
                    )
                )
            )
            await asyncio.sleep(0.9)
            self.assertEqual(app.session.health["capture"]["state"], "restarting")
            await app.stop_session()
        self.assertEqual(app.session.state, "saved")
        self.assertEqual(sum(bool(line.get("gap")) for line in app.session.lines), 1)
        self.assertGreaterEqual(
            sum(line["speaker"] == "You" for line in app.session.lines), 2
        )

    async def test_stop_finds_already_dead_capture_and_saves_gap(self):
        self.plan("die")

        async def wait_for_stop(pipeline, run):
            await pipeline.stop_requested.wait()

        with (
            patch.object(audio, "STALL_SECONDS", 5.0),
            patch.object(audio.Pipeline, "_watch_capture", wait_for_stop),
        ):
            await app.start_session()
            assert app.pipeline is not None
            pipeline = app.pipeline
            await self.until(
                lambda: bool(
                    pipeline.capture and pipeline.capture.returncode is not None
                )
            )
            self.assertIsNone(pipeline.gap_start)
            await asyncio.sleep(0.05)
            await app.stop_session()
        folder = store.call_dir(app.session.call_id)
        self.assertIn("when the call stopped]", (folder / "transcript.md").read_text())
        self.assertEqual(sum(bool(line.get("gap")) for line in app.session.lines), 1)

    async def test_sleep_inclusive_call_clock_drives_gap_and_stop(self):
        # Simulate the continuous clock advancing over sixty seconds of sleep while Python's
        # regular monotonic clock does not. No OS sleep, server or real device is involved.
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(audio.time, "clock_gettime", return_value=100.0) as continuous,
            patch.object(audio.time, "monotonic", return_value=10.0),
        ):
            start = app.begin_call()
            self.assertEqual(start, 100.0)
            pipeline = audio.Pipeline(
                FAKES / "cc-capture",
                Path("unused"),
                AsyncMock(),
                AsyncMock(),
                whisper_port=1,
                started_at=start,
            )
            try:
                pipeline.gap_start = pipeline.outage_started = 101.0
                continuous.return_value = 161.25
                reader = asyncio.StreamReader()
                reader.feed_data(struct.pack("<cIf", b"S", 1, 0.0))
                reader.feed_eof()
                run = audio.CaptureRun(SimpleNamespace(stdout=reader))
                await pipeline._read_capture(run)
                marker = pipeline.on_segment.await_args.args[0]
                self.assertAlmostEqual(marker.start, 1.0)
                self.assertAlmostEqual(marker.end, 61.25, delta=0.001)
                self.assertIn("1 minute and 0 seconds", marker.text)
                continuous.return_value = 164.0
                pipeline.request_stop()
                self.assertEqual(pipeline.stop_at, 164.0)
                self.assertEqual(pipeline.audio_seconds(), 64.0)
                continuous.assert_called_with(time.CLOCK_MONOTONIC)
            finally:
                await pipeline.client.aclose()
            app.session.state = "idle"

    async def test_same_helper_resumes_after_sleep_without_merging_audio_across_gap(
        self,
    ):
        segment, health = AsyncMock(), AsyncMock()
        pipeline = audio.Pipeline(
            FAKES / "cc-capture",
            Path("unused"),
            segment,
            health,
            whisper_port=1,
            use_mic=False,
            started_at=100.0,
        )
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("<cIf", b"S", 1, 0.0))
        reader.feed_eof()
        run = audio.CaptureRun(
            SimpleNamespace(stdout=reader, returncode=None),
            frames={"S": 101.0},
            first_frame=100.8,
            steady_since={"S": 100.8},
        )
        pipeline.run = run
        try:
            with patch.object(audio, "call_clock", return_value=161.25):
                await pipeline._read_capture(run)
            gaps = [
                call.args[0] for call in segment.await_args_list if call.args[0].gap
            ]
            self.assertEqual(len(gaps), 1)
            self.assertAlmostEqual(gaps[0].start, 1.0)
            self.assertAlmostEqual(gaps[0].end, 61.25, delta=0.001)
            self.assertAlmostEqual(gaps[0].gap_seconds, 60.25, delta=0.001)
        finally:
            pipeline.request_stop()
            await pipeline._close_alert()
            await pipeline.client.aclose()

    async def test_unexpected_supervisor_and_health_exceptions_retry(self):
        self.plan("die", "ok")
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        real_recover = pipeline._recover_capture
        real_health = pipeline.on_health
        errors = []

        async def flaky_recover(*args):
            if "supervisor" not in errors:
                errors.append("supervisor")
                raise TypeError("fictional supervisor fault")
            return await real_recover(*args)

        async def flaky_health(component, state, message):
            if (
                component == "capture"
                and state == "restarting"
                and "health" not in errors
            ):
                errors.append("health")
                raise ArithmeticError("fictional health callback fault")
            await real_health(component, state, message)

        with (
            patch.object(pipeline, "_recover_capture", side_effect=flaky_recover),
            patch.object(pipeline, "on_health", side_effect=flaky_health),
        ):
            await self.until(
                lambda: (
                    len(self.recordings()) == 2
                    and app.session.health["capture"]["state"] == "ok"
                ),
                timeout=3,
            )
        self.assertEqual(errors, ["supervisor", "health"])
        self.assertFalse(pipeline.capture_watch.done())
        self.assertEqual(sum(bool(line.get("gap")) for line in app.session.lines), 1)

    async def test_reader_gap_callback_failure_retries_same_marker(self):
        self.plan("die", "ok")
        await app.start_session()
        assert app.pipeline is not None
        pipeline = app.pipeline
        original = pipeline.on_segment
        attempts = []

        async def flaky_segment(segment):
            if segment.gap:
                attempts.append(segment)
                if len(attempts) == 1:
                    raise TypeError("fictional reader callback fault before commit")
                if len(attempts) == 2:
                    await original(segment)
                    raise TypeError("fictional reader callback fault after commit")
            await original(segment)

        with patch.object(pipeline, "on_segment", side_effect=flaky_segment):
            await self.until(
                lambda: (
                    len(self.recordings()) >= 4
                    and app.session.health["capture"]["state"] == "ok"
                ),
                timeout=4,
            )
        self.assertGreaterEqual(len(attempts), 3)
        self.assertFalse(pipeline.capture_watch.done())
        await app.stop_session()
        self.assertEqual(sum(bool(line.get("gap")) for line in app.session.lines), 1)
        self.assertEqual(
            (store.call_dir(app.session.call_id) / "transcript.md")
            .read_text()
            .count("[Recording was off"),
            1,
        )

    async def test_stop_during_initial_hung_helper_startup_is_prompt(self):
        self.plan("hung_start")
        with (
            patch.object(audio, "CAPTURE_READY_SECONDS", 30),
            patch.object(app, "start_loops", wraps=app.start_loops) as loops,
        ):
            starting = asyncio.create_task(app.start_session())
            try:
                await self.until(
                    lambda: bool(self.invocations.exists() and self.recordings())
                )
                assert app.pipeline is not None
                helper = app.pipeline.capture
                assert helper is not None
                start = time.monotonic()
                await asyncio.wait_for(app.stop_session(), 4)
                await starting
                self.assertLess(time.monotonic() - start, 3)
                self.assertIsNotNone(helper.returncode)
                self.assertEqual(app.session.state, "saved")
                loops.assert_not_called()
            finally:
                if not starting.done():
                    await app.stop_session()
                    await starting
        self.assertEqual(len(self.recordings()), 1)

    async def test_capturing_without_any_frames_is_not_listening(self):
        os.environ["FAKE_CAPTURE_MODE"] = "no_frames"
        with self.assertRaises(RuntimeError) as caught:
            await app.start_session()
        self.assertIn("No audio arrived", str(caught.exception))
        self.assertEqual(app.session.state, "failed")

    async def test_a_silent_microphone_is_reported(self):
        self.plan("silent_mic", "only_system")
        await app.start_session()
        for _ in range(90):
            await asyncio.sleep(0.1)
            if app.session.health.get("capture", {}).get("state") == "degraded":
                break
        self.assertIn("microphone", app.session.health["capture"]["message"])
        await asyncio.sleep(0.6)
        self.assertEqual(len(self.recordings()), 2)
        self.assertEqual(app.session.health["capture"]["state"], "degraded")

    async def test_whisper_port_already_taken_is_refused(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            os.environ["CALL_COACH_WHISPER_PORT"] = str(busy.getsockname()[1])
            with self.assertRaises(RuntimeError) as caught:
                await app.start_session()
        self.assertIn("already in use", str(caught.exception))

    async def test_whisper_that_cannot_start_is_reported(self):
        os.environ["FAKE_WHISPER_MODE"] = "crash"
        with self.assertRaises(RuntimeError) as caught:
            await app.start_session()
        self.assertIn("failed to load model", str(caught.exception))

    async def test_failed_transcription_is_recorded_not_dropped(self):
        os.environ["FAKE_WHISPER_MODE"] = "fail_inference"
        await app.start_session()
        await asyncio.sleep(3.5)
        await app.stop_session()
        self.assertTrue(any(l.get("failed") for l in app.session.lines))

    async def test_two_starts_at_once_make_one_call(self):
        await asyncio.gather(app.start_session(), app.start_session())
        self.assertEqual(app.session.state, "listening")
        pipeline = app.pipeline
        await app.start_session()
        self.assertIs(app.pipeline, pipeline)

    async def test_a_failed_save_can_be_retried(self):
        await app.start_session()
        real = store.write_atomic
        calls = {"n": 0}

        def flaky(path, text):
            if path.name == "transcript.md":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("disk full")
            return real(path, text)

        store.write_atomic = flaky
        try:
            await app.stop_session()
            self.assertEqual(app.session.state, "save_failed")
            await app.stop_session()  # Stop again retries the save
        finally:
            store.write_atomic = real
        self.assertEqual(app.session.state, "saved")

    async def test_an_interrupted_call_is_saved_at_the_next_start(self):
        await app.start_session()
        await app.checkpoint()
        call_id = app.session.call_id
        app.session.state = "idle"  # pretend the process died without stopping
        await app.pipeline.stop(drain=False)
        app.pipeline = None
        self.assertIn(call_id, app.recover_interrupted())
        self.assertTrue(store.read_index()[0].get("recovered"))
        self.assertTrue((store.call_dir(call_id) / "results.md").exists())


class DoctorTests(unittest.TestCase):
    def test_doctor_checks_alert_executable_without_opening_it(self):
        import contextlib
        import io
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "invented-model.bin"
            model.write_bytes(b"fake")
            alert = Path(folder) / "alert"
            for executable in (None, False, True):
                with self.subTest(executable=executable):
                    if executable is not None:
                        alert.write_text("fake")
                        alert.chmod(0o700 if executable else 0o600)
                    out = io.StringIO()
                    check = SimpleNamespace(
                        stdout=json.dumps(
                            {"screen_recording": True, "microphone": "allowed"}
                        )
                    )
                    mics = SimpleNamespace(
                        stdout=json.dumps(
                            [{"id": "m", "name": "Test mic", "default": True}]
                        )
                    )
                    heard = {
                        "call_audio_seconds": 5,
                        "mic_seconds": 5,
                        "call_audio_peak": 0.1,
                        "mic_peak": 0.1,
                        "log": "",
                    }
                    with (
                        patch.object(
                            doctor.shutil, "which", return_value="fake-whisper"
                        ),
                        patch.object(
                            doctor.subprocess, "run", side_effect=[check, mics]
                        ) as invoked,
                        patch.object(doctor, "listen", return_value=heard),
                        contextlib.redirect_stdout(out),
                    ):
                        result = doctor.run(
                            {"model": str(model), "alert_bin": str(alert)},
                            FAKES / "cc-capture",
                        )
                    self.assertEqual(result, 0 if executable else 1)
                    if not executable:
                        self.assertRegex(
                            out.getvalue(), r"\[FIX \].*alert.*scripts/install\.sh"
                        )
                        self.assertIn("1 thing(s) to fix", out.getvalue())
                    self.assertTrue(
                        all(
                            str(alert) not in call.args[0]
                            for call in invoked.call_args_list
                        )
                    )

    def test_doctor_reports_missing_permission(self):
        import contextlib
        import io

        from callcoach import doctor

        os.environ["FAKE_CAPTURE_MODE"] = "deny"
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = doctor.run({}, FAKES / "cc-capture")
        finally:
            os.environ.pop("FAKE_CAPTURE_MODE")
        self.assertEqual(code, 1)
        self.assertIn(
            "Screen & System Audio Recording permission: not given", out.getvalue()
        )


if __name__ == "__main__":
    unittest.main()
