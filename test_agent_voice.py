"""Offline agent voice checks. Run with python -B -m unittest test_agent_voice."""

import base64
import ctypes
import gc
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import agent_voice
import app as app_module
from app import App
from memory import MemoryStore
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve


HERE = Path(__file__).resolve().parent
POWERSHELL = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def find_hook():
    """Return the speak.ps1 to test: a given one, or the installed one. Never an older one, which uses the network."""
    given = os.getenv("WORKSPACE_VOICE_HOOK")
    for path in [Path(given)] if given else [parent / "Agents/Scripts/speak.ps1" for parent in HERE.parents]:
        if path.is_file() and "WORKSPACE_VOICE_MUTEX" in path.read_text(encoding="utf-8"):
            return path
    return None


HOOK = find_hook()


class AgentVoiceTest(unittest.TestCase):
    """Uses a temporary folder and a mutex name of its own, never the real ones."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.local = Path(folder.name)
        self.folder = self.local / "WorkspaceVoice/agent-voice"
        self.folder.mkdir(parents=True)
        self.mutex = rf"Local\WorkspaceVoiceTest-{uuid4().hex}"
        self.environment = {**os.environ, "LOCALAPPDATA": str(self.local), "WORKSPACE_VOICE_MUTEX": self.mutex}
        for change in (patch("agent_voice.FOLDER", self.folder), patch("agent_voice.MUTEX", self.mutex),
                       patch("agent_voice.start_app"), patch("agent_voice.list_terminals", side_effect=OSError)):
            change.start()
            self.addCleanup(change.stop)

    def reply(self, text, terminal="t4", age=0):
        path = self.folder / f"reply-{uuid4().hex}.json"
        path.write_text(json.dumps({"terminal": terminal, "text": text}), encoding="utf-8")
        os.utime(path, ns=(time.time_ns() - age * 10**9,) * 2)
        return path

    def replies(self):
        return list(self.folder.glob("reply-*"))


class SpeechTextTests(unittest.TestCase):
    def check(self, markdown, expected):
        self.assertEqual(agent_voice.speech_text(markdown), expected)

    def test_code_tables_and_addresses_are_dropped(self):
        self.check("Before\n\n```python\nprint('no')\n```\n\nAfter", "Before. After.")
        self.check("Before\n~~~~\n```\n~~~\nno\n~~~~\nAfter", "Before. After.")
        self.check("- Step\n  ```\n  no\n  ```\n- Next", "Step. Next.")
        self.check("Unclosed\n```\nno", "Unclosed.")
        self.check("Costs:\n\n| A | B |\n|---|:-:|\n| 1 | 2 |\n\nDone", "Costs: Done.")
        self.check("A | B\n--- | ---\n1 | 2\n\nDone", "Done.")
        self.check("See [the guide](https://example.com/a_(b)) or https://example.com/x_y_z.", "See the guide or.")
        self.check("Go to <https://example.com> (www.example.com/a) now", "Go to now.")
        self.check("[a][1] and ![chart](c.png)\n\n[1]: https://example.com", "a and chart.")
        self.check("In [[Current Focus]] and [[Life Dashboard|the dashboard]]", "In Current Focus and the dashboard.")

    def test_marks_are_removed_and_code_words_kept(self):
        self.check("**Bold *both* words**, _soft_, ~~old~~ and `__init__`", "Bold both words, soft, old and __init__.")
        self.check("Keep snake_case_name and 2 * 3 * 4", "Keep snake_case_name and 2 * 3 * 4.")
        self.check(r"A literal \*star\* and `a*b*c`", "A literal *star* and a*b*c.")
        self.check("Uses ```one line``` here", "Uses one line here.")

    def test_headings_and_bullets_end_as_sentences(self):
        self.check("## Result ##\nIt works\nas planned\n---\n- first,\n- [x] second!\n  still second\n1. third\n> quoted",
                   "Result. It works as planned. first. second! still second. 1. third quoted.")
        self.check("**Title:**\n* “Yes.”", "Title: “Yes.”")

    def test_nothing_left_is_empty(self):
        for text in ("", "```\ncode\n```", "https://example.com", "---\n\n| a |\n|---|\n| b |", "**  **"):
            self.assertEqual(agent_voice.speech_text(text), "", text)

    def test_long_text_is_cut_at_a_sentence(self):
        sentence = "This sentence mentions version 2.5 of voice.py today."
        spoken = agent_voice.speech_text(" ".join([sentence] * 60))
        self.assertTrue(spoken.endswith(f"{sentence} The rest is on screen."))
        self.assertLessEqual(len(spoken), 1500 + 23)
        self.assertGreater(len(spoken), 1400)
        exact = "a" * 1499 + "."
        self.check(exact, exact)
        spoken = agent_voice.speech_text("- item with no end\n" * 200)
        self.assertTrue(spoken.endswith("item with no end. The rest is on screen."))
        spoken = agent_voice.speech_text("word " * 1000)
        self.assertTrue(spoken.endswith("word. The rest is on screen."))
        started = time.monotonic()
        for awkward in ("*" * 50000, "`" * 50000, "[" * 50000, "_a" * 25000, " " * 50000 + "x", "|-" * 25000,
                        "# " + "a " * 25000, "(" * 50000):
            agent_voice.speech_text(awkward)
        self.assertLess(time.monotonic() - started, 5)


class SelectionTests(AgentVoiceTest):
    def test_on_switch_and_off(self):
        self.reply("old")
        self.assertEqual(agent_voice.main(["on", "t4", "José’s  “lead”\n"]), 0)
        self.assertEqual(agent_voice.read_agent(), {"terminal": "t4", "name": "José’s “lead”"})
        self.assertEqual(self.replies(), [])
        agent_voice.start_app.assert_called_once()
        self.assertEqual(agent_voice.main(["on", "t1b", ""]), 0)
        self.assertEqual(agent_voice.read_agent(), {"terminal": "t1b", "name": "t1b"})
        self.assertFalse(agent_voice.turn_off("t4"))
        self.assertIsNotNone(agent_voice.read_agent())
        self.reply("old")
        self.assertEqual(agent_voice.main(["off"]), 0)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_bad_requests_change_nothing(self):
        with patch("sys.stderr"):
            for arguments in (["on", "vps/t7", "x"], ["on", "../t4", "x"], ["on", "t4\n", "x"], ["on", "t4"], [], ["what"]):
                self.assertEqual(agent_voice.main(arguments), 1, arguments)
        self.assertEqual(list(self.folder.iterdir()), [])
        agent_voice.start_app.assert_not_called()

    def test_failed_start_turns_off_again(self):
        agent_voice.start_app.side_effect = FileNotFoundError
        with patch("sys.stderr"):
            self.assertEqual(agent_voice.main(["on", "t4", "Lead"]), 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_damaged_agent_file_is_off(self):
        for text in ("", "[]", '{"terminal": 4, "name": "x"}', '{"terminal": "t4"}', '{"terminal": "vps/t4", "name": ""}'):
            (self.folder / "agent.json").write_text(text)
            self.assertIsNone(agent_voice.read_agent(), text)

    def test_change_waits_for_a_reader(self):
        agent_voice.turn_on("t4", "Lead")
        reader = open(self.folder / "agent.json")
        threading.Timer(0.1, reader.close).start()
        agent_voice.turn_on("t5", "Other")
        self.assertEqual(agent_voice.read_agent()["terminal"], "t5")

    def test_newest_reply_is_taken_and_all_are_deleted(self):
        self.reply("older", age=2)
        self.reply("newest", age=1)
        self.reply("other", terminal="t5")
        for damaged in (b"{", b"\xff\xfe", b"[]", b'{"terminal": "t4", "text": 5}'):
            (self.folder / f"reply-{uuid4().hex}.json").write_bytes(damaged)
        partial = self.folder / "reply-1.tmp"
        partial.write_text("{")
        self.assertEqual(agent_voice.take_replies("t4"), "newest")
        self.assertEqual(self.replies(), [partial])
        self.assertIsNone(agent_voice.take_replies("t4"))
        self.reply("while off")
        self.assertIsNone(agent_voice.take_replies(None))
        self.assertEqual(self.replies(), [partial])

    def test_reply_that_cannot_be_deleted_yet_is_read_once_later(self):
        path = self.reply("busy")
        with open(path):
            self.assertIsNone(agent_voice.take_replies("t4"))
        self.assertEqual(agent_voice.take_replies("t4"), "busy")

    def test_agent_check_needs_a_clear_answer(self):
        def answer(**changes):
            return json.dumps({"terminals": [{"address": "t4", "agent": "claude-code", "state": "live", **changes}]}).encode()

        for output, gone in ((answer(), False), (answer(agent="pwsh.exe"), True), (answer(state="exited"), True),
                             (answer(address="t5"), True), (b"", False), (b"[]", False), (b'{"terminals": null}', False)):
            with patch("agent_voice.list_terminals", return_value=output):
                self.assertEqual(agent_voice.agent_gone("t4"), gone, output)
        for error in (OSError, subprocess.TimeoutExpired("hc", 8), subprocess.CalledProcessError(1, "hc")):
            with patch("agent_voice.list_terminals", side_effect=error):
                self.assertFalse(agent_voice.agent_gone("t4"))


class SingleInstanceTests(AgentVoiceTest):
    HOLD = """
        import sys, agent_voice
        print(agent_voice.open_app(keep_agent="keep" in sys.argv), flush=True)
        sys.stdin.read()
    """

    def test_simultaneous_launches_give_one_app(self):
        started = [subprocess.Popen([sys.executable, "-B", "-c", textwrap.dedent(self.HOLD)], cwd=HERE, env=self.environment,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(4)]
        try:
            answers = [process.stdout.readline().strip() for process in started]
            self.assertEqual(sorted(answers), ["False", "False", "False", "True"])
            self.assertTrue(agent_voice.app_running())
            self.assertFalse(agent_voice.open_app(keep_agent=True))
            agent_voice.turn_on("t4", "Lead")
            agent_voice.start_app.assert_not_called()
            # A crashed app must not block the next one, which starts off
            started[answers.index("True")].kill()
            started[answers.index("True")].wait()
            self.assertFalse(agent_voice.app_running())
            self.assertTrue(agent_voice.open_app(keep_agent=False))
            self.assertIsNone(agent_voice.read_agent())
        finally:
            agent_voice.close_app()
            for process in started:
                process.communicate()

    def test_only_an_app_opened_by_on_keeps_the_agent(self):
        agent_voice.turn_on("t4", "Lead")
        self.assertTrue(agent_voice.open_app(keep_agent=True))
        self.assertEqual(agent_voice.read_agent()["terminal"], "t4")
        agent_voice.close_app()
        self.assertIsNone(agent_voice.read_agent())
        self.assertFalse(agent_voice.app_running())

    def test_second_launch_shows_the_first_window(self):
        with (patch("agent_voice.open_app", return_value=False) as opened, patch("agent_voice.show_window") as shown,
              patch("app.open_window") as window, patch("sys.argv", ["app.py", agent_voice.KEEP_AGENT])):
            app_module.main()
        opened.assert_called_once_with(keep_agent=True)
        shown.assert_called_once()
        window.assert_not_called()

    def test_runtime_matches_the_launcher(self):
        workspace = self.local / "Workspace"
        packages = workspace / "Agents/.snapshot/workspace-voice-test-deps"
        packages.mkdir(parents=True)
        (packages / "sounddevice.py").touch()
        for location in ("Code/workspace-voice/app.py", "Code/workspace-voice-wt/agent-voice/app.py"):
            with patch("agent_voice.APP", workspace / location), patch("agent_voice.APP_DATA", self.local):
                command, environment = agent_voice.app_command()
            self.assertEqual(command, [r"C:\Python313\pythonw.exe", "-B", str(workspace / location), agent_voice.KEEP_AGENT])
            self.assertEqual(environment["PYTHONPATH"], str(packages))
        python = self.local / "venv/Scripts/pythonw.exe"
        python.parent.mkdir(parents=True)
        python.touch()
        with patch("agent_voice.APP_DATA", self.local):
            self.assertEqual(agent_voice.app_command()[0][0], str(python))

    def test_app_survives_the_end_of_the_program_that_started_it(self):
        """Runs "on" in a job that ends everything in it, as Herdr may, with a stand-in for the app."""
        done = self.local / "done.txt"
        stand_in = self.local / "app.py"
        stand_in.write_text(f"import sys, time; time.sleep(1.5); open({str(done)!r}, 'w').write(' '.join(sys.argv[1:]))")
        kernel = ctypes.WinDLL("kernel32")
        kernel.CreateJobObjectW.restype = ctypes.c_void_p
        job = ctypes.c_void_p(kernel.CreateJobObjectW(None, None))
        limits = (ctypes.c_uint32 * 36)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION; LimitFlags follows two 64-bit times
        limits[4] = 0x2000 | 0x800  # Kill on close, breakaway allowed
        self.assertTrue(kernel.SetInformationJobObject(job, 9, limits, ctypes.sizeof(limits)))
        parent = subprocess.Popen([sys.executable, "-B", "-c", textwrap.dedent("""
            import sys, time, agent_voice
            from pathlib import Path
            sys.stdin.readline()
            agent_voice.app_command = lambda: ([sys.executable, "-B", sys.argv[1], agent_voice.KEEP_AGENT], None)
            print(agent_voice.main(["on", "t4", "Lead"]), flush=True)
            time.sleep(30)
        """), str(stand_in)], cwd=HERE, env=self.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertTrue(kernel.AssignProcessToJobObject(job, ctypes.c_void_p(int(parent._handle))))
        parent.stdin.write("\n")
        parent.stdin.flush()
        self.assertEqual(parent.stdout.readline().strip(), "0")
        kernel.CloseHandle(job)
        parent.communicate(timeout=5)
        self.assertFalse(done.exists())
        deadline = time.monotonic() + 8
        while not (done.exists() and done.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(done.read_text(), agent_voice.KEEP_AGENT)


class WindowTests(AgentVoiceTest):
    """The real window with faked devices and speech, no saved files and no network."""

    def setUp(self):
        super().setUp()
        self.spoken = []
        self.release = threading.Event()  # Lets readings finish
        self.failure = None
        self.speakers = True
        self.streams = []
        test = self

        async def speak(session, text, voice, generation, user_stopped):
            test.spoken.append((await text.get(), voice))
            session.emit("status", "Speaking")
            if test.failure:
                raise test.failure
            while not test.release.is_set():
                await app_module.asyncio.sleep(0.01)
            session.emit("status", "Ready")

        def output(**options):
            if not test.speakers:
                raise ValueError("No speakers")
            stream = SimpleNamespace(active=True, closed=False)
            stream.start = lambda: options["callback"](bytearray(960), 480, None, None)
            stream.close = lambda: setattr(stream, "closed", True)
            test.streams.append(stream)
            return stream

        for change in (
            patch("app.load_settings", lambda: {"openai_key": "o", "eleven_key": "e", "voice": "one"}),
            patch("app.save_settings"), patch("app.list_voices", lambda key: [("one", "Ann")]),
            patch("app.MemoryStore", lambda: MemoryStore(self.local / "memories.md")),
            patch("app.VoiceSession.speak", speak), patch("app.SPEAKER_TAIL", 0),
            patch("sounddevice.RawOutputStream", output), patch("sounddevice.query_devices", lambda *a: {"name": "Fake"}),
            patch("sounddevice.RawInputStream", side_effect=AssertionError("microphone opened")),
            patch("websockets.asyncio.client.connect", side_effect=AssertionError("network used")),
            patch.dict(os.environ),
        ):
            change.start()
            self.addCleanup(change.stop)
        for name in ("OPENAI_API_KEY", "ELEVEN_LABS_API_KEY"):
            os.environ.pop(name, None)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.close)
        self.app = App(self.root, [], [], {})
        agent_voice.turn_on("t4", "Lead")
        self.app.watch_agent()

    def close(self):
        self.release.set()
        if self.app.reading:
            self.app.reading.cut()
            self.app.reading.thread.join(3)
        try:
            self.root.destroy()
        except tk.TclError:
            pass  # The test closed it
        del self.app, self.root
        gc.collect()  # Tk objects freed by a later test's thread would stall it

    def wait(self, condition, timeout=4):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, f"spoken={self.spoken} status={self.app.status.get()}")
            self.root.update()
            time.sleep(0.005)

    def settle(self, seconds=0.5):
        end = time.monotonic() + seconds
        self.wait(lambda: time.monotonic() >= end)

    def read(self, text):
        self.reply(text)
        self.wait(lambda: self.spoken and self.spoken[-1][0] == text)

    def shown(self):
        return self.app.reply.get("1.0", "end-1c")

    def buttons(self):
        return [str(button["state"]) for button in (self.app.start_button, self.app.cut_button, self.app.replay_button)]

    def test_reply_is_read_with_the_chosen_voice_and_can_be_replayed(self):
        self.assertEqual(self.app.agent_name.get(), "Lead (t4)")
        self.reply("**Hello** there")
        self.wait(lambda: self.spoken)
        self.assertEqual(self.spoken, [("Hello there.", "one")])
        self.assertEqual(self.shown(), "**Hello** there")
        self.assertEqual(self.buttons(), ["normal", "normal", "disabled"])
        self.assertEqual(self.replies(), [])
        self.release.set()
        self.wait(lambda: self.app.reading is None)
        self.assertEqual(self.app.status.get(), "Ready")
        self.assertTrue(all(stream.closed for stream in self.streams))
        self.assertEqual(self.buttons(), ["normal", "disabled", "normal"])
        self.app.replay()
        self.wait(lambda: len(self.spoken) == 2 and self.app.reading is None)
        self.assertEqual(self.spoken[1], self.spoken[0])

    def test_only_the_newest_waiting_reply_follows_the_current_one(self):
        self.read("One.")
        for text in ("Two.", "Three."):
            self.reply(text)
            self.wait(lambda: self.app.waiting == text)
        self.assertEqual(len(self.spoken), 1)
        self.assertEqual(self.shown(), "One.")
        self.release.set()
        self.wait(lambda: len(self.spoken) == 2 and self.app.reading is None)
        self.assertEqual(self.spoken[1][0], "Three.")

    def test_interrupt_stops_the_reading(self):
        self.read("One.")
        reading = self.app.reading
        self.app.interrupt()
        self.assertTrue(reading.stop.is_set())
        self.assertEqual(self.app.status.get(), "Ready")
        self.wait(lambda: self.app.reading is None)
        self.assertEqual(self.buttons(), ["normal", "disabled", "normal"])
        self.assertEqual(len(self.spoken), 1)

    def test_switching_and_turning_off_stop_the_reading_and_drop_waiting_replies(self):
        self.read("One.")
        self.reply("Two.")
        self.wait(lambda: self.app.waiting)
        agent_voice.turn_on("t5", "Other")
        self.reply("Late from the first agent.")
        self.wait(lambda: self.app.agent_name.get() == "Other (t5)" and self.app.reading is None)
        self.reply("From five.", terminal="t5")
        self.wait(lambda: len(self.spoken) == 2)
        self.assertEqual(self.spoken[1][0], "From five.")
        agent_voice.turn_off()
        self.wait(lambda: self.app.agent_name.get() == "Off" and self.app.reading is None)
        self.reply("While off.", terminal="t5")
        self.wait(lambda: not self.replies())
        self.settle(0.1)
        self.assertEqual(len(self.spoken), 2)

    def test_replies_are_held_during_a_call_and_start_cuts_a_reading(self):
        self.read("One.")
        reading = self.app.reading
        calls = []

        def run(config):
            calls.append((reading.stop.is_set(), reading.thread.is_alive()))
            self.app.stop.wait(5)
            self.app.events.put(("ended", None))

        self.app.run = run
        self.app.start()
        self.wait(lambda: calls)
        self.assertEqual(calls, [(True, False)])
        for text in ("Two.", "Three."):
            self.reply(text)
            self.wait(lambda: self.app.waiting == text)
        self.settle(0.2)
        self.assertEqual(len(self.spoken), 1)
        self.assertEqual(self.buttons(), ["disabled", "normal", "disabled"])
        self.app.stop_call()
        self.wait(lambda: len(self.spoken) == 2)
        self.assertEqual(self.spoken[1][0], "Three.")

    def test_problems_leave_the_text_and_a_working_app(self):
        self.app.saved["eleven_key"] = ""
        self.reply("No key.")
        self.wait(lambda: self.shown() == "No key.")
        self.assertIn("Add an ElevenLabs key", self.app.status.get())
        self.app.saved["eleven_key"] = "e"
        self.reply("```\ncode\n```")
        self.wait(lambda: "code" in self.shown())
        self.assertIn("nothing to read", self.app.status.get())
        self.speakers = False
        self.reply("No speakers.")
        self.wait(lambda: self.shown() == "No speakers." and self.app.reading is None)
        self.assertIn("speakers are unavailable", self.app.status.get())
        self.assertEqual(self.spoken, [])
        self.speakers = True
        self.failure = RuntimeError("Private words")
        with self.assertLogs("workspace_voice") as log:
            self.reply("Private words.")
            self.wait(lambda: self.shown() == "Private words." and self.app.reading is None)
        self.assertNotIn("Private", " ".join(log.output))
        self.assertIn("could not be read aloud", self.app.status.get())
        self.failure = None
        self.release.set()
        self.read("Works again.")

    def test_agent_that_ended_is_turned_off_and_no_answer_is_not(self):
        with patch("app.AGENT_CHECK", 0):
            self.app.next_check = 0
            self.settle()
            self.assertEqual(self.app.agent_name.get(), "Lead (t4)")
            with patch("agent_voice.list_terminals", return_value=b'{"terminals": []}'):
                self.wait(lambda: self.app.agent_name.get() == "Off")
        self.assertIsNone(agent_voice.read_agent())

    def test_window_closes_during_a_reading_even_if_it_is_stuck(self):
        self.read("One.")
        self.app.close()
        with patch.object(self.app, "reading", SimpleNamespace(stop=threading.Event(), cut=lambda: None)):
            with patch("app.CLOSE_TIMEOUT", 0.3):
                self.app.close_by = None
                started = time.monotonic()
                self.app.close()
                with self.assertRaises(tk.TclError):
                    while time.monotonic() - started < 3:
                        self.root.update()
                        self.root.winfo_exists()
                        time.sleep(0.01)
        self.assertLess(time.monotonic() - started, 2)


class SpeechTests(unittest.IsolatedAsyncioTestCase):
    async def test_reading_uses_only_elevenlabs_and_plays_everything(self):
        """The real speech code against a stand-in for ElevenLabs on this computer."""
        received = []
        played = bytearray()
        audio = bytes(range(1, 241)) * 40

        async def handler(socket):
            async for message in socket:
                received.append(json.loads(message))
                if "close_socket" in received[-1]:
                    await socket.send(json.dumps({"audio": base64.b64encode(audio).decode()}))
                    await socket.send(json.dumps({"is_final": True}))

        def output(callback, **options):
            stream = SimpleNamespace(active=True, start=lambda: threading.Thread(target=play, daemon=True).start())
            stream.close = lambda: setattr(stream, "active", False)

            def play():
                while stream.active:
                    block = bytearray(960)
                    callback(block, 480, None, None)
                    played.extend(block)
                    time.sleep(0.005)

            return stream

        events = queue.SimpleQueue()
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with (patch("sounddevice.RawOutputStream", output), patch("sounddevice.query_devices", lambda *a: {"name": "Fake"}),
                  patch("websockets.asyncio.client.connect",
                        lambda url, **options: connect(f"ws://127.0.0.1:{port}", proxy=None, **options))):
                reading = app_module.Reading("Hello there.", {"eleven_key": "e", "output": None, "input": None}, events,
                                             lambda: "one")
                reading.thread.start()
                await app_module.asyncio.to_thread(reading.thread.join, 8)
        self.assertFalse(reading.thread.is_alive())
        self.assertEqual(received[1], {"inputs": [{"text": "Hello there. ", "voice_id": "one"}]})
        self.assertIn(audio, bytes(played))
        shown = []
        while not events.empty():
            shown.append(events.get_nowait()[1][1])
        self.assertIn(("status", "Ready"), shown)
        self.assertEqual(shown[-1], ("ended", None))


class PrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_text_is_not_logged_for_agent_replies(self):
        async def server():
            yield json.dumps({"error": "bad_input", "message": "Private words", "code": 1008})

        for private in (True, False):
            session = app_module.VoiceSession({"private": private}, queue.SimpleQueue(), threading.Event(),
                                              queue.SimpleQueue(), lambda: "one")
            with self.assertLogs("workspace_voice") as log, self.assertRaises(RuntimeError):
                await session.receive_speech(server(), 0, None, "one")
            self.assertEqual("Private" in " ".join(log.output), not private)


@unittest.skipUnless(HOOK, "The new speak.ps1 is not installed. Set WORKSPACE_VOICE_HOOK to its path.")
class HookTests(AgentVoiceTest):
    TEXT = "Café – “curly” it’s 日本 <b> & \\path\\\nline two"

    def run_hook(self, terminal="t4", data=None):
        environment = {name: value for name, value in self.environment.items() if name != "HC_TERMINAL_ID"}
        if terminal:
            environment["HC_TERMINAL_ID"] = terminal
        if data is None:
            data = json.dumps({"hook_event_name": "Stop", "last_assistant_message": self.TEXT}, ensure_ascii=False).encode()
        result = subprocess.run([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HOOK)],
                                input=data, capture_output=True, env=environment, timeout=20,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))

    def test_reply_reaches_the_app_exactly(self):
        self.assertTrue(HOOK.read_bytes().isascii())
        agent_voice.turn_on("t4", "José")
        self.assertTrue(agent_voice.open_app(keep_agent=True))
        self.addCleanup(agent_voice.close_app)
        self.run_hook()
        path, = self.replies()
        self.assertRegex(path.name, r"^reply-[0-9a-f]{32}\.json$")
        self.assertEqual(json.loads(path.read_bytes()), {"terminal": "t4", "text": self.TEXT})  # A BOM would fail here
        self.assertEqual(agent_voice.take_replies("t4"), self.TEXT)

    def test_silent_cases_write_nothing(self):
        agent_voice.turn_on("t4", "Lead")
        self.run_hook()  # The app isn't running
        self.assertTrue(agent_voice.open_app(keep_agent=True))
        self.addCleanup(agent_voice.close_app)
        self.run_hook(terminal=None)
        self.run_hook(terminal="t5")
        for data in (b"", b"not json", b"{}", b'{"last_assistant_message": null}', b'{"last_assistant_message": "  "}'):
            self.run_hook(data=data)
        agent_voice.turn_off()
        self.run_hook()
        self.assertEqual(self.replies(), [])


if __name__ == "__main__":
    unittest.main()
