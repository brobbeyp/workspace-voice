"""Offline checks of the engine without its window. Run with python -B -m unittest test_engine."""

import http.server
import io
import json
import logging
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

# Before anything can read it: no test may ever use the real key
os.environ.pop("OPENAI_API_KEY", None)
os.environ.pop("ELEVEN_LABS_API_KEY", None)

import engine
from engine import Engine
from memory import MemoryStore
import settings


HERE = Path(__file__).resolve().parent
SAVED = {"openai_key": "saved-openai-key", "eleven_key": "saved-eleven-key", "voice": "one"}
WINDOWS = {"OPENAI_API_KEY": "windows-openai-key", "ELEVEN_LABS_API_KEY": "windows-eleven-key"}
SECRETS = (*(SAVED[name] for name in ("openai_key", "eleven_key")), *WINDOWS.values(), "typed-secret")


class Service(http.server.BaseHTTPRequestHandler):
    """Stands in for OpenAI and ElevenLabs on this computer."""

    def do_GET(self):
        self.server.requests.append((self.path, self.headers))
        status, headers = self.server.answer
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if status == 200:
            self.wfile.write(b'{"data": [], "voices": [{"voice_id": "one", "name": "Ann"}], "has_more": false}')
        else:
            self.wfile.write(b'{"detail": "typed-secret"}')  # Must never be shown or logged

    def log_message(self, *arguments):
        pass


def serve(test, answer=(200, {})):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Service)
    server.answer = answer
    server.requests = []
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server


class EngineTest(unittest.TestCase):
    """The engine with a temporary settings file and folders, and a local stand-in for both services."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.local = Path(folder.name)
        self.path = self.local / "settings.dat"
        self.service = serve(self)
        self.opened = Mock()
        self.forward = Mock()
        self.log = io.StringIO()
        handler = logging.StreamHandler(self.log)
        logger = logging.getLogger("workspace_voice")
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.setLevel, level)
        self.addCleanup(logger.removeHandler, handler)
        (self.local / "agent-voice").mkdir()
        for change in (
            patch("engine.load_settings", lambda: settings.load_settings(self.path)),
            patch("engine.save_settings", lambda values: settings.save_settings(values, self.path)),
            patch("engine.MemoryStore", lambda: MemoryStore(self.local / "memories.md")),
            patch("engine.OPENAI_MODELS_URL", f"{self.service.url}/v1/models"),
            patch("voice.VOICES_URL", f"{self.service.url}/voices"),
            patch("agent_voice.FOLDER", self.local / "agent-voice"),
            patch("agent_voice.list_terminals", side_effect=OSError),
            patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
        ):
            change.start()
            self.addCleanup(change.stop)
        for name in (*WINDOWS, "WORKSPACE_VOICE_OPENAI_MODEL"):
            os.environ.pop(name, None)

    def engine(self, saved=SAVED, windows=False, **options):
        if saved is not None:
            settings.save_settings(saved, self.path)
        if windows:
            os.environ.update(WINDOWS)
        return Engine([], [], open_settings=self.opened, bring_forward=self.forward, **options)

    def wait(self, app, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, app.state)
            app.poll()
            time.sleep(0.005)

    def on_disk(self):
        return settings.load_settings(self.path)

    def assert_private(self, app):
        shown = json.dumps(app.snapshot(), ensure_ascii=False) + self.log.getvalue()
        for secret in SECRETS:
            self.assertNotIn(secret, shown)


class WithoutAWindowTests(EngineTest):
    def test_engine_works_where_tkinter_cannot_be_imported(self):
        program = textwrap.dedent("""
            import sys
            sys.modules["tkinter"] = None  # Importing it now fails
            import engine
            engine.load_settings = lambda: {}
            app = engine.Engine([], [])
            app.start()
            app.poll()
            print(app.snapshot()["settings_status"])
        """)
        environment = {**os.environ, "LOCALAPPDATA": str(self.local)}
        result = subprocess.run([sys.executable, "-B", "-c", program], cwd=HERE, env=environment, capture_output=True,
                                text=True, timeout=30, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.stdout.strip(), "Enter both API keys and click Save settings.")

    def test_snapshot_is_plain_data_without_keys(self):
        app = self.engine(windows=True)
        snapshot = app.snapshot()
        self.assertEqual(json.loads(json.dumps(snapshot)), snapshot)
        self.assertEqual(snapshot["keys"]["openai"],
                         {"set": True, "source": "windows", "note": "Using the key set in Windows"})
        for name in ("input_options", "output_options", "input_selected", "output_selected", "device_notice"):
            self.assertIn(name, snapshot)
        self.assert_private(app)
        snapshot["voice_options"].append("changed")
        self.assertEqual(app.state["voice_options"], [{"id": "one", "label": "one"}])

    def test_unavailable_device_and_log_are_told(self):
        app = self.engine({**SAVED, "input": ["USB mic", "MME"]})
        snapshot = app.snapshot()
        self.assertEqual(snapshot["input_selected"], "USB mic · MME (unavailable)")
        self.assertEqual(snapshot["input_options"], ["Windows default", "USB mic · MME (unavailable)"])
        self.assertIn("unavailable", snapshot["device_notice"])
        app.log_unavailable()
        self.assertEqual(app.state["settings_status"], "Could not write the local diagnostic log.")

    def test_saving_clears_the_device_notice_only_once_no_device_is_unavailable(self):
        app = self.engine({**SAVED, "input": ["USB mic", "MME"], "output": ["USB speakers", "MME"]})
        notice = app.snapshot()["device_notice"]
        microphone, speakers = "USB mic · MME (unavailable)", "USB speakers · MME (unavailable)"
        for selected, expected in (((microphone, "Windows default"), notice),
                                   (("Windows default", speakers), notice),
                                   (("Windows default", "Windows default"), "")):
            with self.subTest(selected=selected):
                self.assertTrue(app.save("", "", "one", *selected))
                self.assertEqual(app.snapshot()["device_notice"], expected)

    def test_changes_are_reported_as_they_happen(self):
        app = self.engine()
        changes = []
        app.changed = lambda name, value: changes.append((name, value))
        app.events.put(("reply_start", None))
        app.events.put(("text", "Hello "))
        app.events.put(("text", "there."))
        app.poll()
        self.assertEqual(changes, [("replay_enabled", False), ("reply", ""),
                                   ("reply_append", "Hello "), ("reply_append", "there.")])
        self.assertEqual(app.snapshot()["reply"], "Hello there.")


class KeyTests(EngineTest):
    def test_which_key_is_in_use(self):
        for confirmed in (None, False, True):
            for saved in ("", " saved "):
                for windows in (None, "", "  ", " windows "):
                    with self.subTest(confirmed=confirmed, saved=saved, windows=windows):
                        stored = {"openai_key": saved, "eleven_key": saved}
                        if confirmed is not None:
                            stored["keys_confirmed"] = confirmed
                        for name in WINDOWS:
                            os.environ.pop(name, None)
                            if windows is not None:
                                os.environ[name] = windows
                        app = self.engine(stored)
                        found = [("saved", saved.strip()), ("windows", (windows or "").strip())]
                        if not confirmed:
                            found.reverse()
                        source, key = next(((source, key) for source, key in found if key), (None, ""))
                        for service in ("openai", "eleven"):
                            self.assertEqual(app.key(service), key)
                            self.assertEqual(app.state["keys"][service]["source"], source)
                            self.assertIs(app.state["keys"][service]["set"], source is not None)
                        notes = {"saved": "Using the key saved here", "windows": "Using the key set in Windows",
                                 None: "No key yet"}
                        self.assertEqual(app.state["keys"]["openai"]["note"], notes[source])

    def save(self, app, openai, eleven):
        return app.save(openai, eleven, "one", "Windows default", "Windows default")

    def test_save_never_copies_a_windows_key(self):
        app = self.engine({"voice": "one"}, windows=True)
        for openai, eleven in (("windows-openai-key", "windows-eleven-key"),
                               (" windows-openai-key\n", "\twindows-eleven-key "), ("", "  ")):
            self.assertTrue(self.save(app, openai, eleven))
            self.assertEqual((self.on_disk()["openai_key"], self.on_disk()["eleven_key"]), ("", ""))
            self.assertIs(self.on_disk()["keys_confirmed"], True)
            self.assertEqual(app.key("openai"), "windows-openai-key")
            self.assertEqual(app.state["keys"]["eleven"]["source"], "windows")

    def test_after_save_a_saved_key_beats_the_windows_one(self):
        app = self.engine(windows=True)
        self.assertEqual(app.key("openai"), "windows-openai-key")  # An old saved key doesn't take over
        self.assertTrue(self.save(app, " typed-secret ", "windows-eleven-key"))
        self.assertEqual(self.on_disk()["openai_key"], "typed-secret")
        self.assertEqual(app.key("openai"), "typed-secret")
        self.assertEqual(app.state["keys"]["openai"]["note"], "Using the key saved here")
        self.assertEqual(self.engine(None).key("openai"), "typed-secret")

    def test_failed_save_keeps_the_previous_keys(self):
        app = self.engine()
        with patch("engine.save_settings", side_effect=OSError):
            self.assertFalse(self.save(app, "typed-secret", ""))
        self.assertEqual(app.key("openai"), "saved-openai-key")

    def test_voice_picker_keeps_the_marker_and_keys(self):
        for stored in (SAVED, {**SAVED, "keys_confirmed": True}, {**SAVED, "keys_confirmed": False}):
            app = self.engine(stored, windows=True)
            app.voices = {"one": "Ann", "two": "Bob"}
            app.choose_voice("two")
            self.assertEqual(self.on_disk(), {**stored, "voice": "two"})

    def test_a_marker_must_be_true_or_false(self):
        for marker in (True, False):
            settings.save_settings({"keys_confirmed": marker}, self.path)
            self.assertIs(self.on_disk()["keys_confirmed"], marker)
        for marker in (1, 0, "true", None):
            settings.save_settings({"keys_confirmed": marker}, self.path)
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                self.on_disk()

    def test_every_use_gets_the_same_key(self):
        app = self.engine({**SAVED, "keys_confirmed": True}, windows=True)
        app.agent = {"terminal": "t4", "name": "Lead"}
        with patch("engine.Talk") as talk:
            talk.return_value = Mock(phase="recording")
            app.start_talk()
        self.assertEqual(talk.call_args.args[1], "saved-openai-key")
        app.talk = None
        app.waiting = "Hello."
        with patch("engine.Reading") as reading:
            app.read_next()
        config = reading.call_args.args[1]
        self.assertEqual((config["openai_key"], config["eleven_key"]), ("saved-openai-key", "saved-eleven-key"))
        app.reading = None
        app.show(start_enabled=True)
        configs = []
        app.run = configs.append
        app.start()
        app.worker.join(3)
        self.assertEqual((configs[0]["openai_key"], configs[0]["eleven_key"]), ("saved-openai-key", "saved-eleven-key"))
        app.load_voices()
        self.wait(app, lambda: app.state["refresh_enabled"])
        self.assertEqual(self.service.requests[-1][1]["xi-api-key"], "saved-eleven-key")


class VoiceListTests(EngineTest):
    def test_snapshot_alone_is_enough_to_pick_a_voice(self):
        app = self.engine()
        snapshot = app.snapshot()
        self.assertEqual((snapshot["voice_choice"], snapshot["voice_options"]), ("one", [{"id": "one", "label": "one"}]))
        changes = {}
        app.changed = changes.__setitem__
        app.voices_loaded(app.voice_request, [("one", "Ann"), ("two", "Bob")], None)
        snapshot = app.snapshot()
        self.assertEqual(snapshot["voice_options"], [{"id": "one", "label": "Ann"}, {"id": "two", "label": "Bob"}])
        self.assertEqual(changes["voice_options"], snapshot["voice_options"])
        app.choose_voice(snapshot["voice_options"][1]["id"])
        self.assertEqual((self.on_disk()["voice"], app.snapshot()["voice_choice"]), ("two", "Bob"))

    def test_a_blank_voice_is_ignored_and_a_voice_is_trimmed(self):
        app = self.engine()
        app.voices = {"one": "Ann", "two": "Bob"}
        before = self.path.read_bytes()
        changes = []
        app.changed = lambda name, value: changes.append(name)
        for value in (None, 7, b"two", ["two"], "", "  \t\n"):
            with self.subTest(value=value):
                changes.clear()
                app.choose_voice(value)
                self.assertEqual((app.current_voice(), self.path.read_bytes()), ("one", before))
                self.assertIn("voice_options", changes)
        app.choose_voice(" two\n")
        self.assertEqual((app.current_voice(), self.on_disk()["voice"]), ("two", "two"))

    def test_a_new_key_loads_even_while_a_list_is_on_its_way(self):
        app = self.engine()
        with patch("engine.threading.Thread") as thread:
            app.load_voices()
            app.refresh_voices()  # The user's Refresh waits
            self.assertEqual((thread.call_count, app.voice_request), (1, 1))
            app.save("", "typed-secret", "one", "Windows default", "Windows default")
            self.assertEqual((thread.call_count, app.voice_request), (2, 2))
        app.voices_loaded(1, [("old", "Old")], None)
        self.assertIsNone(app.voices)
        self.assertFalse(app.state["refresh_enabled"])


class GuardTests(EngineTest):
    AGENT = {"terminal": "t4", "name": "Lead"}

    def test_actions_refuse_while_their_buttons_are_off(self):
        app = self.engine()
        app.stop_call()
        app.interrupt()
        app.agent_reply = "Hello."
        app.replay()
        app.send_talk()
        app.start_talk()
        app.press_talk()
        self.assertIsNone(app.microphone_token())
        self.assertEqual((app.state["status"], app.stop.is_set(), app.waiting, app.talk, app.reading),
                         ("Ready to start", False, None, None, None))
        self.assertTrue(app.commands.empty())
        app.show(start_enabled=False)
        app.start()
        self.assertIsNone(app.worker)

    def test_actions_refuse_while_closing(self):
        app = self.engine()
        app.agent, app.agent_reply = self.AGENT, "Hello."
        app.worker, app.talk = None, None
        app.show(stop_enabled=True, interrupt_enabled=True, replay_enabled=True, reconnect_enabled=True)
        app.close_by = time.monotonic() + 3
        with patch("engine.Talk", side_effect=AssertionError("talked")), patch("engine.threading.Thread") as thread:
            app.start()
            app.start_talk()
            app.replay()
            app.test_keys("typed-secret", "typed-secret")
            thread.assert_not_called()
        app.worker = Mock()
        app.talk = Mock(phase="recording")
        app.stop_call()
        app.interrupt()
        app.send_talk()
        app.reconnect_microphone(app.call_number, None)
        app.talk.finish.assert_not_called()
        self.assertEqual((app.stop.is_set(), app.commands.empty(), app.waiting), (False, True, None))

    def test_a_microphone_is_reconnected_only_in_the_call_it_was_chosen_for(self):
        app = self.engine()
        app.run = lambda config: None
        app.start()
        app.events.put(("microphone", True))
        app.poll()
        token = app.microphone_token()
        app.reconnect_microphone(token, None)
        self.assertEqual(app.commands.get_nowait(), ("microphone", None))
        app.events.put(("ended", None))
        app.poll()
        app.start()
        app.reconnect_microphone(token, None)
        self.assertTrue(app.commands.empty())

    def test_presses_from_herdr_obey_the_buttons_and_a_missing_key_opens_settings(self):
        app = self.engine()
        for button in ("stop", "interrupt", "replay", "send"):
            app.press_from_herdr(button)
        self.assertTrue(app.commands.empty())
        self.opened.assert_not_called()
        app.saved["eleven_key"] = ""
        app.press_from_herdr("start")
        self.opened.assert_called_once_with()
        self.forward.assert_called_once_with()
        self.assertIsNone(app.worker)


class KeyCheckTests(EngineTest):
    def check(self, app, openai="typed-secret", eleven="typed-secret"):
        app.test_keys(openai, eleven)
        self.wait(app, lambda: "Testing" not in app.state["openai_test"] + app.state["eleven_test"])
        return app.state["openai_test"], app.state["eleven_test"]

    def test_working_keys_go_only_in_their_header_and_are_not_saved(self):
        app = self.engine()
        before = self.path.read_bytes()
        self.assertEqual(self.check(app, " typed-secret\n", "typed-secret "),
                         ("OpenAI: The key works.", "ElevenLabs: The key works."))
        headers = {path.split("?")[0]: headers for path, headers in self.service.requests}
        self.assertEqual(headers["/v1/models"]["Authorization"], "Bearer typed-secret")
        self.assertIsNone(headers["/v1/models"]["xi-api-key"])
        self.assertEqual(headers["/voices"]["xi-api-key"], "typed-secret")
        self.assertIsNone(headers["/voices"]["Authorization"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(app.key("openai"), "saved-openai-key")
        self.assert_private(app)

    def test_each_refusal(self):
        app = self.engine()
        for status, openai, eleven in (
            (401, "OpenAI: The key was refused.", "did not accept"),
            (403, "OpenAI: The key is valid but may lack permissions, so try a call.", "did not accept"),
            (500, "OpenAI: Unexpected answer (HTTP 500). Try again later.", "HTTP 500"),
        ):
            self.service.answer = status, {}
            results = self.check(app)
            self.assertEqual(results[0], openai)
            self.assertIn(eleven, results[1])
            self.assertIn(f"http={status}", self.log.getvalue())
        self.assert_private(app)

    def test_a_redirect_is_not_followed(self):
        elsewhere = serve(self)
        app = self.engine()
        for status in (301, 302, 303, 307, 308):
            self.service.answer = status, {"Location": f"{elsewhere.url}/taken"}
            self.assertEqual(self.check(app), (f"OpenAI: Unexpected answer (HTTP {status}). Try again later.",
                                               f"ElevenLabs: Unexpected answer (HTTP {status}). Try again later."))
        self.assertEqual(elsewhere.requests, [])
        self.assert_private(app)

    def test_network_failure(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        app = self.engine()
        with (patch("engine.OPENAI_MODELS_URL", f"http://127.0.0.1:{port}/"),
              patch("voice.VOICES_URL", f"http://127.0.0.1:{port}/")):
            openai, eleven = self.check(app)
        self.assertEqual(openai, "OpenAI: Could not be reached. Check the network and try again.")
        self.assertRegex(eleven, "Could not reach ElevenLabs|too long")
        self.assert_private(app)

    def test_an_unexpected_error_shows_and_logs_nothing_from_it(self):
        app = self.engine()
        with (patch("engine.urllib.request.build_opener", side_effect=RuntimeError("typed-secret")),
              patch("engine.list_voices", side_effect=RuntimeError("typed-secret"))):
            self.assertEqual(self.check(app), ("OpenAI: The key could not be tested.",
                                               "ElevenLabs: The key could not be tested."))
        self.assertIn("RuntimeError", self.log.getvalue())
        self.assert_private(app)

    def test_empty_and_malformed_keys_send_nothing(self):
        app = self.engine()
        with patch("engine.threading.Thread") as thread:
            app.test_keys("  ", "")
            self.assertEqual((app.state["openai_test"], app.state["eleven_test"]),
                             ("OpenAI: No key entered.", "ElevenLabs: No key entered."))
            for key in ("typed\nsecret", "typed-secret•"):
                app.test_keys(key, key)
                self.assertEqual((app.state["openai_test"], app.state["eleven_test"]),
                                 ("OpenAI: The key contains invalid characters.",
                                  "ElevenLabs: The key contains invalid characters."))
            thread.assert_not_called()
        self.assertEqual(self.service.requests, [])
        self.assert_private(app)

    def test_an_older_result_is_ignored(self):
        app = self.engine()
        with patch("engine.threading.Thread"):
            app.test_keys("typed-secret", "typed-secret")
            app.test_keys("typed-secret", "")
        app.events.put(("key_test", (1, "openai", "Old")))
        app.events.put(("key_test", (1, "eleven", "Old")))
        app.poll()
        self.assertEqual((app.state["openai_test"], app.state["eleven_test"]),
                         ("OpenAI: Testing…", "ElevenLabs: No key entered."))
        app.events.put(("key_test", (2, "openai", "New")))
        app.poll()
        self.assertEqual(app.state["openai_test"], "OpenAI: New")


class WindowKeyTests(EngineTest):
    """The window's key fields, with the real window."""

    def test_fields_start_and_stay_with_the_key_in_use(self):
        import gc
        import tkinter as tk
        from app import App

        settings.save_settings(SAVED, self.path)
        os.environ.update(WINDOWS)
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(gc.collect)
        self.addCleanup(root.destroy)
        app = App(root, [], [], {})
        app.engine.events.put(app.engine.events.get(timeout=5))  # The voice list
        app.poll()
        self.assertEqual((app.openai_key.get(), app.eleven_key.get()), tuple(WINDOWS.values()))
        self.assertEqual(app.openai_note.get(), "Using the key set in Windows")
        app.openai_key.set("")
        app.eleven_key.set("typed-secret")
        app.apply_settings()
        self.assertEqual((app.openai_key.get(), app.eleven_key.get()), ("windows-openai-key", "typed-secret"))
        self.assertEqual(app.eleven_note.get(), "Using the key saved here")
        app.engine.events.put(app.engine.events.get(timeout=5))  # The list for the new key
        app.poll()
        app.test_keys()
        deadline = time.monotonic() + 5
        while app.test_results.get().count("works") < 2:
            self.assertLess(time.monotonic(), deadline, app.test_results.get())
            root.update()
            time.sleep(0.01)


if __name__ == "__main__":
    unittest.main()
