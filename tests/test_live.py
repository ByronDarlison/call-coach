"""Spoken live-test command, with fakes for the service, the helper and say. No sound and no network."""

import io
import json
import logging
import shutil
import unittest
from pathlib import Path

from callcoach import livetest, store

OUR = "20261211-150000-abc123"
OTHER = "20260101-120000-ffffff"
MIC_ID = "mic-brio-uid"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeSay:
    def __init__(self, events: list) -> None:
        self.events = events
        self.service: FakeService
        self.available_calls = 0
        self.missing: set[str] = set()
        self.spoken_devices: list[str] = []

    def available(self, name: str) -> bool:
        self.available_calls += 1
        return name not in self.missing

    def speak(self, text: str, device_name: str, voice: str) -> None:
        self.events.append("speak")
        self.spoken_devices.append(device_name)
        self.service.on_speak()

    def write(self, text: str, path: Path, voice: str) -> None:
        self.events.append("write")
        Path(path).write_bytes(b"AIFF")


class FakeSpeaker:
    def __init__(self, events: list) -> None:
        self.events = events
        self.service: FakeService
        self.level = 0.25
        self.changed: list[float] = []
        self.plays: list[Path] = []
        self.launched = False
        self.quit_called = False
        self.mic_checks = 0
        self.busy_mic = False
        self.volume_calls: list[tuple[str, float | None]] = []
        self.launch_device: str | None = None

    def ensure(self) -> str | None:
        return None

    def mic_in_use(self, name: str) -> str:
        self.mic_checks += 1
        return "yes" if self.busy_mic else "no"

    def volume(self, name: str, new: float | None = None) -> float | None:
        self.volume_calls.append((name, new))
        if new is None:
            return self.level
        self.changed.append(new)
        self.level = new
        return new

    def launch(self, folder: Path, device: str | None = None) -> None:
        # Play mode can name an output device. None keeps the system default output.
        self.launched = True
        self.launch_device = device

    def play(self, folder: Path, audio: Path) -> None:
        self.events.append("play")
        self.plays.append(audio)
        self.service.on_play()

    def quit(self, folder: Path | None) -> None:
        self.quit_called = True


class FakeService:
    def __init__(self, speaker: FakeSpeaker, say: FakeSay) -> None:
        self.speaker = speaker
        self.say = say
        speaker.service = self
        say.service = self
        self.call_id: str | None = None
        self.state = "idle"
        self.next: int | None = None
        self.loaded: str | None = None
        self.asked: set[int] = set()
        self.ticked: set[int] = set()
        self.heard: list[str] = []
        self.foreign = False
        self.defer_foreign = False
        self.arm_foreign = False
        self.stops: list[str] = []
        self.device_posts: list[dict] = []
        self.mic = None
        self.app = None
        self.dev_status = 404
        self.mic_list = [{"id": MIC_ID, "name": "MX Brio"}]

    def on_speak(self) -> None:
        self.heard.append("You")
        number = len([item for item in self.heard if item == "You"])
        self.asked.add(number)
        self.next = number + 1 if number < 3 else None

    def on_play(self) -> None:
        self.heard.append("Them")
        number = len([item for item in self.heard if item == "Them"])
        self.ticked.add(number)
        if number == 1 and self.arm_foreign:
            self.defer_foreign = True

    def snapshot(self, foreign: bool = False) -> dict:
        if foreign:
            return {
                "call_id": OTHER,
                "running": True,
                "state": "listening",
                "file": "other-questions.md",
                "questions": [],
                "next": {"key": "1", "by": "order"},
            }
        questions = []
        for number in (1, 2, 3):
            answered = number in self.ticked
            questions.append(
                {
                    "number": number,
                    "key": str(number),
                    "asked": number in self.asked,
                    "answered": answered,
                    "status": "answered" if answered else "open",
                }
            )
        nxt = None if self.next is None else {"key": str(self.next), "by": "order"}
        return {
            "call_id": self.call_id,
            "running": self.state == "listening",
            "state": self.state,
            "file": self.loaded,
            "questions": questions,
            "next": nxt,
        }

    def transcript(self) -> str:
        body = "\n".join(f"**{speaker}** (0:00): line" for speaker in self.heard)
        return "# Practice checklist: transcript\n\n" + (body + "\n" if body else "")

    def tool(self, name: str, arguments: dict | None = None):
        if name == "get_session":
            if self.defer_foreign:
                self.defer_foreign = False
                self.foreign = True
                return self.snapshot(False)
            return self.snapshot(self.foreign)
        if name == "get_transcript":
            return self.transcript()
        if name == "load_questions_file":
            assert arguments is not None
            self.loaded = arguments["path"]
            return "Loaded 3 questions from the invented file."
        if name == "start_call":
            self.call_id = OUR
            self.state = "listening"
            self.next = 1
            return {"state": "listening", "call_id": OUR}
        if name == "stop_call":
            assert self.call_id is not None
            self.stops.append(self.call_id)
            self._save()
            self.state = "saved"
            return {"state": "saved", "call_id": self.call_id, "saved": self.saved}
        raise AssertionError(name)

    def _save(self) -> None:
        assert self.call_id is not None
        assert self.loaded is not None
        folder = store.call_dir(self.call_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "results.json").write_text(
            json.dumps({"call_id": self.call_id, "questions_path": self.loaded}),
            encoding="utf-8",
        )
        (folder / "transcript.md").write_text("private transcript\n", encoding="utf-8")
        (folder / "results.md").write_text("private results\n", encoding="utf-8")
        root = Path(self.loaded).parent
        transcript = root / "questions-stamp-transcript.md"
        results = root / "questions-stamp-results.md"
        transcript.write_text("beside transcript\n", encoding="utf-8")
        results.write_text("beside results\n", encoding="utf-8")
        self.saved = [str(transcript), str(results)]
        existing = [
            entry
            for entry in store.read_index()
            if not (isinstance(entry, dict) and entry.get("id") == self.call_id)
        ]
        existing.append(
            {
                "id": self.call_id,
                "title": "Practice checklist",
                "started": "2026-12-11T15:00:00",
                "questions": self.loaded,
                "folder": str(folder),
                "transcript": str(transcript),
                "results": str(results),
            }
        )
        store.write_atomic(store.CALLS_INDEX, json.dumps(existing, indent=1))

    def page(self, method: str, path: str, body: dict | None = None):
        if path == "/api/dev-line" and method == "POST":
            return self.dev_status, {}
        if path == "/api/devices" and method == "GET":
            apps = (
                [{"id": livetest.BUNDLE, "name": "CCSpeaker"}]
                if self.speaker.launched
                else []
            )
            return 200, {
                "ok": True,
                "mics": self.mic_list,
                "mic": self.mic,
                "apps": apps,
                "app": self.app,
            }
        if path == "/api/device" and method == "POST":
            self.device_posts.append(dict(body or {}))
            if body is not None:
                if "mic" in body:
                    self.mic = body["mic"]
                if "app" in body:
                    self.app = body["app"]
            return 200, {"ok": True, "result": None}
        return 500, {"ok": False}

    def close(self) -> None:
        return None


class LibraryLogTests(unittest.TestCase):
    def test_live_test_silences_http_logs(self) -> None:
        saved = {
            name: logging.getLogger(name).level for name in ("httpx", "httpcore", "mcp")
        }
        try:
            for name in saved:
                logging.getLogger(name).setLevel(logging.INFO)
            livetest.silence_library_logs()
            for name in saved:
                self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING)
        finally:
            for name, level in saved.items():
                logging.getLogger(name).setLevel(level)


class LiveTestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[str] = []
        self.speaker = FakeSpeaker(self.events)
        self.say = FakeSay(self.events)
        self.service = FakeService(self.speaker, self.say)
        self.clock = Clock()
        self.out = io.StringIO()
        self.improvements = store.SUPPORT / "improvements.json"
        self.saved_improvements = (
            self.improvements.read_text(encoding="utf-8")
            if self.improvements.is_file()
            else None
        )
        self.index_bytes = (
            store.CALLS_INDEX.read_text(encoding="utf-8")
            if store.CALLS_INDEX.is_file()
            else None
        )
        other = store.call_dir(OTHER)
        self.other_existed = other.exists()
        other.mkdir(parents=True, exist_ok=True)
        (other / "keep.txt").write_text("keep\n", encoding="utf-8")
        calls = [
            entry
            for entry in store.read_index()
            if not (isinstance(entry, dict) and entry.get("id") == OTHER)
        ]
        calls.append(
            {
                "id": OTHER,
                "title": "Other",
                "started": "2026-01-01T12:00:00",
                "questions": "other-questions.md",
                "folder": str(other),
                "transcript": "other-transcript",
                "results": "other-results",
            }
        )
        store.write_atomic(store.CALLS_INDEX, json.dumps(calls, indent=1))
        self.before_index = store.read_index()
        self.before_folders = self._folders()

    def tearDown(self) -> None:
        folder = store.SUPPORT / "calls" / OUR
        if folder.exists():
            shutil.rmtree(folder)
        other = store.SUPPORT / "calls" / OTHER
        if other.exists() and not self.other_existed:
            shutil.rmtree(other)
        if self.index_bytes is None:
            if store.CALLS_INDEX.exists():
                store.CALLS_INDEX.unlink()
        else:
            store.CALLS_INDEX.write_text(self.index_bytes, encoding="utf-8")
        if self.saved_improvements is None:
            if self.improvements.exists():
                self.improvements.unlink()
        else:
            self.improvements.write_text(self.saved_improvements, encoding="utf-8")

    def _folders(self) -> set[str]:
        calls = store.SUPPORT / "calls"
        if not calls.is_dir():
            return set()
        return {path.name for path in calls.iterdir() if path.is_dir()}

    def _run(self) -> int:
        # The audible speaker, microphone and volume path moved behind --audible.
        # These three flags still override that option's defaults.
        return livetest.main(
            [
                "--audible",
                "--speakers",
                "Mac mini Speakers",
                "--mic",
                "MX Brio",
                "--volume",
                "0.85",
            ],
            service=self.service,
            speaker=self.speaker,
            say=self.say,
            clock=self.clock,
            sleep=self.clock.sleep,
            out=self.out,
        )

    def _main(self, argv: list[str]) -> int:
        return livetest.main(
            argv,
            service=self.service,
            speaker=self.speaker,
            say=self.say,
            clock=self.clock,
            sleep=self.clock.sleep,
            out=self.out,
        )

    def test_pass_restores_settings_and_removes_only_its_call(self) -> None:
        for line in livetest.QUESTION_LINES:
            self.assertGreaterEqual(len(line.split()), 7)
        self.assertEqual(len(livetest.ANSWERS), 3)
        self.improvements.write_text(
            json.dumps(
                {
                    "transcription-gap": {
                        "occurrences": {OUR: "one invented note", OTHER: "keep this"}
                    }
                }
            ),
            encoding="utf-8",
        )
        code = self._run()
        text = self.out.getvalue()
        lines = text.splitlines()
        self.assertEqual(
            lines,
            [
                "PREFLIGHT PASS",
                "STEP 1/6 speaker=You heard=You ticks=none hint=Next in order ask-next=1 PASS",
                "STEP 2/6 speaker=Them heard=Them ticks=1 hint=Next in order ask-next=2 PASS",
                "STEP 3/6 speaker=You heard=You ticks=1 hint=Next in order ask-next=2 PASS",
                "STEP 4/6 speaker=Them heard=Them ticks=1,2 hint=Next in order ask-next=3 PASS",
                "STEP 5/6 speaker=You heard=You ticks=1,2 hint=Next in order ask-next=3 PASS",
                "STEP 6/6 speaker=Them heard=Them ticks=1,2,3 hint=none ask-next=none PASS",
                "LIVE TEST PASS",
                "settings restored yes; test call removed yes",
            ],
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.events,
            [
                "write",
                "write",
                "write",
                "speak",
                "play",
                "speak",
                "play",
                "speak",
                "play",
            ],
        )
        self.assertEqual(self.service.stops, [OUR])
        self.assertEqual(
            self.service.device_posts,
            [
                {"mic": MIC_ID, "app": livetest.BUNDLE},
                {"mic": None, "app": None},
            ],
        )
        self.assertIsNone(self.service.mic)
        self.assertIsNone(self.service.app)
        self.assertEqual(self.speaker.level, 0.25)
        self.assertEqual(self.speaker.changed, [0.85, 0.25])
        self.assertNotIn(OUR, [entry.get("id") for entry in store.read_index()])
        self.assertIn(OTHER, [entry.get("id") for entry in store.read_index()])
        self.assertEqual(self.before_index, store.read_index())
        self.assertNotIn(OUR, self._folders())
        self.assertEqual(self.before_folders, self._folders())
        self.assertEqual(
            (store.call_dir(OTHER) / "keep.txt").read_text(encoding="utf-8"), "keep\n"
        )
        findings = json.loads(self.improvements.read_text(encoding="utf-8"))
        occurrences = findings["transcription-gap"]["occurrences"]
        self.assertNotIn(OUR, occurrences)
        self.assertEqual(occurrences[OTHER], "keep this")
        self.assertNotIn("meeting", text)
        self.assertNotIn(MIC_ID, text)
        self.assertNotIn(OUR, text)
        self.assertTrue(self.service.loaded)
        assert self.service.loaded is not None
        self.assertNotIn(str(Path(self.service.loaded).parent), text)

    def test_busy_refuses_before_sound_or_settings(self) -> None:
        self.service.state = "listening"
        code = self._run()
        text = self.out.getvalue()
        self.assertEqual(code, 2)
        self.assertEqual(
            text.splitlines(),
            [
                "REFUSED: Call Coach is not idle.",
                "settings restored yes; test call removed yes",
            ],
        )
        self.assertEqual(self.events, [])
        self.assertEqual(self.say.available_calls, 0)
        self.assertEqual(self.speaker.mic_checks, 0)
        self.assertEqual(self.speaker.changed, [])
        self.assertFalse(self.speaker.launched)
        self.assertEqual(self.service.device_posts, [])
        self.assertEqual(self.service.stops, [])
        self.assertEqual(self.speaker.level, 0.25)
        self.assertEqual(self.before_index, store.read_index())

    def test_foreign_call_stops_nothing_and_restores(self) -> None:
        self.service.arm_foreign = True
        code = self._run()
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertEqual(
            text.splitlines()[:3],
            [
                "PREFLIGHT PASS",
                "STEP 1/6 speaker=You heard=You ticks=none hint=Next in order ask-next=1 PASS",
                "STEP 2/6 speaker=Them heard=Them ticks=1 hint=Next in order ask-next=2 PASS",
            ],
        )
        self.assertEqual(
            text.splitlines()[-2:],
            [
                "LIVE TEST FAIL: step 3 a different call appeared",
                "settings restored yes; test call removed no",
            ],
        )
        self.assertNotIn("LIVE TEST PASS", text)
        self.assertEqual(self.events, ["write", "write", "write", "speak", "play"])
        self.assertEqual(self.service.stops, [])
        self.assertIsNone(self.service.mic)
        self.assertIsNone(self.service.app)
        self.assertEqual(self.speaker.level, 0.25)
        self.assertEqual(self.speaker.changed, [0.85, 0.25])
        self.assertEqual(self.before_index, store.read_index())
        self.assertEqual(
            (store.call_dir(OTHER) / "keep.txt").read_text(encoding="utf-8"), "keep\n"
        )
        self.assertNotIn(OUR, text)
        self.assertNotIn(MIC_ID, text)

    def test_silent_default_routes_both_devices_and_skips_volume(self) -> None:
        self.service.mic_list = [
            {"id": "bh-2ch", "name": "BlackHole 2ch"},
            {"id": MIC_ID, "name": "MX Brio"},
        ]
        code = self._main([])
        self.assertEqual(code, 0)
        self.assertEqual(
            self.say.spoken_devices, ["BlackHole 2ch", "BlackHole 2ch", "BlackHole 2ch"]
        )
        self.assertEqual(self.speaker.launch_device, "BlackHole 16ch")
        self.assertEqual(self.events.count("play"), 3)
        self.assertEqual(
            self.service.device_posts[0], {"mic": "bh-2ch", "app": livetest.BUNDLE}
        )
        self.assertEqual(self.speaker.volume_calls, [])
        self.assertEqual(self.speaker.changed, [])
        self.assertIn("LIVE TEST PASS", self.out.getvalue())

    def test_missing_blackhole_2ch_refuses_before_sound(self) -> None:
        code = self._main([])
        text = self.out.getvalue()
        self.assertEqual(code, 2)
        self.assertEqual(
            text.splitlines()[0],
            (
                "REFUSED: BlackHole 2ch is missing. Install it with brew install --cask blackhole-2ch, "
                "then restart the Mac's sound service."
            ),
        )
        self.assertNotIn("BlackHole 16ch", text)
        self.assertEqual(self.events, [])
        self.assertFalse(self.speaker.launched)
        self.assertEqual(self.speaker.volume_calls, [])
        self.assertEqual(self.service.device_posts, [])

    def test_missing_blackhole_16ch_refuses_before_sound(self) -> None:
        self.service.mic_list = [{"id": "bh-2ch", "name": "BlackHole 2ch"}]
        self.say.missing.add("BlackHole 16ch")
        code = self._main([])
        text = self.out.getvalue()
        self.assertEqual(code, 2)
        self.assertEqual(
            text.splitlines()[0],
            (
                "REFUSED: BlackHole 16ch is missing. Install it with brew install --cask blackhole-16ch, "
                "then restart the Mac's sound service."
            ),
        )
        self.assertNotIn("blackhole-2ch", text)
        self.assertEqual(self.events, [])
        self.assertFalse(self.speaker.launched)
        self.assertEqual(self.speaker.volume_calls, [])
        self.assertEqual(self.service.device_posts, [])

    def test_audible_keeps_the_old_speaker_mic_and_volume(self) -> None:
        code = self._main(["--audible"])
        self.assertEqual(code, 0)
        self.assertEqual(
            self.say.spoken_devices,
            ["Mac mini Speakers", "Mac mini Speakers", "Mac mini Speakers"],
        )
        self.assertIsNone(self.speaker.launch_device)
        self.assertEqual(
            self.service.device_posts[0], {"mic": MIC_ID, "app": livetest.BUNDLE}
        )
        self.assertEqual(self.speaker.changed, [0.85, 0.25])
        self.assertIn("LIVE TEST PASS", self.out.getvalue())

    def test_audible_flags_still_choose_mic_speakers_and_volume(self) -> None:
        self.service.mic_list = [
            {"id": MIC_ID, "name": "MX Brio"},
            {"id": "desk-mic", "name": "Desk Mic"},
        ]
        code = self._main(
            [
                "--audible",
                "--speakers",
                "Desk Speakers",
                "--mic",
                "Desk Mic",
                "--volume",
                "0.4",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.say.spoken_devices, ["Desk Speakers", "Desk Speakers", "Desk Speakers"]
        )
        self.assertIsNone(self.speaker.launch_device)
        self.assertEqual(
            self.service.device_posts[0], {"mic": "desk-mic", "app": livetest.BUNDLE}
        )
        self.assertEqual(self.speaker.changed, [0.4, 0.25])

    def test_routing_flags_without_audible_stay_silent(self) -> None:
        self.service.mic_list = [
            {"id": "bh-2ch", "name": "BlackHole 2ch"},
            {"id": MIC_ID, "name": "MX Brio"},
        ]
        code = self._main(
            ["--speakers", "Mac mini Speakers", "--mic", "MX Brio", "--volume", "0.85"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.say.spoken_devices, ["BlackHole 2ch", "BlackHole 2ch", "BlackHole 2ch"]
        )
        self.assertEqual(self.speaker.launch_device, "BlackHole 16ch")
        self.assertEqual(self.service.device_posts[0]["mic"], "bh-2ch")
        self.assertEqual(self.speaker.volume_calls, [])
