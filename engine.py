"""Everything Workspace Voice does apart from drawing its window.

All methods are called from one thread, the window's. Background threads report only through the event queue,
which poll() reads. What a window shows is in state, and changed(name, value) is called for each change.
"""

import asyncio
from collections import Counter
import http.client
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request

import agent_voice
from diagnostics import LOG, failure_details, log_exception
from memory import MemoryStore
from settings import load_settings, save_settings
from talk import GONE, SWITCHED, TURNED_OFF, Talk
from voice import (SPEECH_MODEL, ConversationDisconnected, VoiceListError, VoiceSession,
                   conversation_model, list_voices, session_error)


AGENT_POLL = 200  # Milliseconds between looks for a new agent reply
AGENT_CHECK = 10  # Seconds between checks that the agent is still there
SPEAKER_TAIL = 0.5  # Seconds the speakers stay open to play what the sound driver still holds
DOUBLE_CLICK = 0.5  # Seconds after a message ends in which a click on Talk is still meant for Send
CLOSE_TIMEOUT = 3  # Longest the window or a new call waits for a cut reading to end

AGENT_ENDED = "The agent is no longer running, so nothing was sent."

DEFAULT_VOICE = "nCS9KsZnxxk2JLwnb4tJ"
DEVICE_NOTICE = "A saved audio device is unavailable. Reconnect it or choose Windows default."
# For each service: its name in the settings file, its Windows variable, and its name in messages
KEYS = {"openai": ("openai_key", "OPENAI_API_KEY", "OpenAI"),
        "eleven": ("eleven_key", "ELEVEN_LABS_API_KEY", "ElevenLabs")}
KEY_NOTES = {"saved": "Using the key saved here", "windows": "Using the key set in Windows", None: "No key yet"}
OPENAI_MODELS_URL = "https://api.openai.com/v1/models"  # Listing models is free, so it tests a key
KEY_TEST_TIMEOUT = 10  # Seconds


class Reading:
    """Reads one agent reply aloud in its own thread. Its events reach the engine as ("reading", (self, event))."""

    def __init__(self, text, config, events, voice):
        self.text = text
        self.events = events
        self.voice = voice
        self.stop = threading.Event()
        self.speakers = None  # Whether they play, once known
        self.session = VoiceSession(config, self, self.stop, queue.SimpleQueue(), voice)
        self.thread = threading.Thread(target=self.run, daemon=True)

    def put(self, event):
        if event[0] == "speaker":
            self.speakers = event[1]
            if not self.speakers:
                return
        self.events.put(("reading", (self, event)))

    def cut(self):
        self.stop.set()
        self.session.playback.cut()

    def run(self):
        try:
            asyncio.run(self.read())
        except Exception as error:
            log_exception("Agent reply", error)
            self.put(("status", "The agent's reply could not be read aloud. It is available as text."))
        finally:
            self.put(("ended", None))

    async def read(self):
        import sounddevice as sd

        def output_callback(outdata, frames, timing, status):
            outdata[:] = self.session.playback.read(frames * 2)

        text = asyncio.Queue()
        for piece in agent_voice.speech_pieces(self.text):
            text.put_nowait(piece)
        text.put_nowait(None)
        output = asyncio.create_task(self.session.monitor_output(sd, output_callback))
        speech = None
        finish = None
        try:
            while not self.stop.is_set() and (finish is None or time.monotonic() < finish):
                if output.done():
                    output.result()
                if self.speakers is False:
                    self.put(("status", "The speakers are unavailable. The agent's reply is available as text."))
                    return
                if self.speakers and speech is None:  # Nothing is sent, or charged, until it can be heard
                    speech = asyncio.create_task(self.session.speak(
                        text, self.voice(), self.session.playback.generation, None))
                if speech is not None and speech.done() and finish is None:
                    speech.result()
                    finish = time.monotonic() + SPEAKER_TAIL
                await asyncio.sleep(0.02)
        finally:
            tasks = [task for task in (speech, output) if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class Engine:
    def __init__(self, devices, host_apis, default_devices=None, open_settings=lambda: None,
                 bring_forward=lambda: None):
        self.open_settings = open_settings  # Shows the Settings, where a key is missing
        self.bring_forward = bring_forward  # Brings the window in front of other programs
        self.changed = lambda name, value: None
        self.state = dict(
            status="Ready to start", settings_status="", mic_status="Mic idle", speaker_status="Speaker idle",
            meter=0, reply="", voice="", voice_choice="", voice_options=[], voice_note="", memory_note="",
            spoken_voice="No audio played yet", model=conversation_model(), speech_model=SPEECH_MODEL,
            mic_name="", speaker_name="", agent_name="Off", talk_label="Talk to agent",
            start_enabled=True, stop_enabled=False, interrupt_enabled=False, replay_enabled=False,
            talk_enabled=False, reconnect_enabled=False, refresh_enabled=True,
            input_options=[], input_selected="", output_options=[], output_selected="", device_notice="",
            keys={}, openai_test="", eleven_test="",
        )
        self.worker = None
        self.call_number = 0
        self.events = queue.SimpleQueue()
        self.stop = threading.Event()
        self.commands = queue.SimpleQueue()
        self.voice_lock = threading.Lock()
        try:
            self.saved = load_settings()  # As in the file. Ask key() which keys are in use.
        except (OSError, ValueError):
            self.saved = {}
            self.show(status="Saved settings could not be loaded. Open Settings to set them again.")
        # The voice comes from Settings only, so a saved choice survives restarts
        self.saved["voice"] = self.saved.get("voice") or DEFAULT_VOICE
        self.voice_id = self.saved["voice"]
        self.show(voice=self.voice_id)
        self.voices = None  # Voice ID to name, once ElevenLabs has listed them
        self.voice_request = 0
        self.key_test = 0  # The newest test of the keys; older results are ignored
        self.default_devices = default_devices or {}
        self.live_devices = {}  # What the current call is really using
        self.spoken_voice_id = None
        self.agent = None  # The Herdr agent whose replies are read aloud
        self.agent_reply = ""  # The last one shown, for Replay
        self.waiting = None  # The newest agent reply not read yet
        self.reading = None
        self.talk = None  # The message being recorded, turned into text or sent
        self.unsent = ""  # The words of the last message, if it wasn't sent
        self.unsent_reason = ""
        self.unsent_for = None  # The terminal they were meant for
        self.talk_ended = float("-inf")
        self.next_check = 0.0
        self.checking = False
        self.ended_agent = None  # The terminal whose voice goes off because its agent ended
        self.close_by = None
        self.memory = MemoryStore()
        self.inputs = self.device_options("input", devices, host_apis, "max_input_channels")
        self.outputs = self.device_options("output", devices, host_apis, "max_output_channels")
        self.show_voice()
        self.show_keys()
        self.show_devices()

    # What a window shows

    def show(self, **values):
        for name, value in values.items():
            self.state[name] = value
            self.changed(name, value)

    def snapshot(self):
        """Everything a window shows, as plain data. It never holds a key."""
        return json.loads(json.dumps(self.state))

    def log_unavailable(self):
        self.show(settings_status="Could not write the local diagnostic log.")

    # Keys

    def windows_key(self, service):
        return os.getenv(KEYS[service][1], "").strip()

    def key_and_source(self, service):
        """Return the key in use and where it comes from: "saved", "windows" or None."""
        saved = (self.saved.get(KEYS[service][0], "").strip(), "saved")
        windows = (self.windows_key(service), "windows")
        # A saved key wins only once Save was clicked in this version, so an old one can't suddenly take over
        order = (saved, windows) if self.saved.get("keys_confirmed") is True else (windows, saved)
        return next((found for found in order if found[0]), ("", None))

    def key(self, service):
        return self.key_and_source(service)[0]

    def show_keys(self):
        keys = {}
        for service in KEYS:
            source = self.key_and_source(service)[1]
            keys[service] = {"set": source is not None, "source": source, "note": KEY_NOTES[source]}
        self.show(keys=keys)

    def test_keys(self, openai_key, eleven_key):
        """Check the keys as typed, without saving them. Each result arrives as an event."""
        if self.close_by is not None:
            return
        self.key_test += 1
        for service, typed, check in (("openai", openai_key, check_openai_key),
                                      ("eleven", eleven_key, check_eleven_key)):
            key = typed.strip()
            if not key:
                self.show_key_test(service, "No key entered.")
            elif not (key.isascii() and key.isprintable()):
                self.show_key_test(service, "The key contains invalid characters.")
            else:
                self.show_key_test(service, "Testing…")
                threading.Thread(target=self.run_key_test, args=(self.key_test, service, check, key),
                                 daemon=True).start()

    def run_key_test(self, test, service, check, key):
        try:
            result = check(key)
        except Exception as error:  # Its message could hold the key, so only the type is logged
            LOG.warning("Key test failed: service=%s type=%s", service, type(error).__name__)
            result = "The key could not be tested."
        self.events.put(("key_test", (test, service, result)))

    def show_key_test(self, service, result):
        self.show(**{f"{service}_test": f"{KEYS[service][2]}: {result}"})

    # Settings and voices

    def device_options(self, direction, devices, host_apis, capability):
        """Return dropdown label to (index, identity) for one direction, and choose the saved one."""
        saved = self.saved.get(direction)
        options = {"Windows default": (None, None)}
        for index, device in enumerate(devices):
            if device[capability]:
                host = host_apis[device["hostapi"]]["name"]
                options[f"{device['name']} · {host} ({index})"] = (index, [device["name"], host])
        selected = next((name for name, (_, identity) in options.items() if identity == saved), None)
        if selected is None:
            selected = f"{saved[0]} · {saved[1]} (unavailable)"
            options[selected] = (None, saved)
            self.show(settings_status=DEVICE_NOTICE, device_notice=DEVICE_NOTICE)
            if self.state["status"] == "Ready to start":
                self.show(status=DEVICE_NOTICE)
        self.show(**{f"{direction}_options": list(options), f"{direction}_selected": selected or "Windows default"})
        return options

    def save(self, openai_key, eleven_key, voice, input_label, output_label):
        """Save the Settings. Returns whether they were saved."""
        candidate = voice.strip()
        if not candidate:
            self.show(settings_status="Enter an ElevenLabs voice ID.")
            return False
        updated = {
            "voice": candidate,
            "input": self.inputs[input_label][1],
            "output": self.outputs[output_label][1],
            "keys_confirmed": True,
        }
        for service, typed in (("openai", openai_key), ("eleven", eleven_key)):
            typed = typed.strip()
            # A Windows key is used as it is, and never copied into the file
            updated[KEYS[service][0]] = "" if typed == self.windows_key(service) else typed
        try:
            save_settings(updated)
        except OSError:
            self.show(settings_status="Could not save settings securely. Your previous settings are still in use.")
            return False
        previous_key = self.key("eleven")
        self.saved = updated
        with self.voice_lock:
            self.voice_id = candidate
        self.show(voice=candidate, input_selected=input_label, output_selected=output_label)
        chosen = (self.inputs[input_label], self.outputs[output_label])
        unavailable = any(index is None and identity is not None for index, identity in chosen)
        self.show(device_notice=DEVICE_NOTICE if unavailable else "")
        self.show_keys()
        self.show_devices()
        if self.key("eleven") != previous_key:
            self.voices = None  # These belong to the previous key's account
            self.load_voices()
        else:
            self.show_voice()
        self.show(settings_status="Settings saved. Voice applies to the next reply. Keys and devices apply to the next call.")
        if self.worker is None and self.talk is None:
            self.show(status="Settings saved")
        return True

    def current_voice(self):
        with self.voice_lock:
            return self.voice_id

    def voice_name(self, voice):
        return (self.voices or {}).get(voice)

    def refresh_voices(self):
        """The user's Refresh, which waits for a list already on its way."""
        if self.state["refresh_enabled"]:
            self.load_voices()

    def load_voices(self):
        """List the account's voices in the background. This never changes the chosen voice."""
        self.voice_request += 1
        request = self.voice_request
        key = self.key("eleven")
        self.show(refresh_enabled=False, voice_note="Loading voices…")
        self.show_voice()

        def fetch():
            try:
                result = list_voices(key), None
            except VoiceListError as error:
                LOG.warning("Voice list unavailable: %s", failure_details(error.__cause__ or error))
                result = None, str(error)
            except Exception as error:
                log_exception("Voice list", error)
                result = None, "Could not list voices. Try Refresh."
            self.events.put(("voices", (request, *result)))

        threading.Thread(target=fetch, daemon=True).start()

    def voices_loaded(self, request, voices, problem):
        if request != self.voice_request:
            return
        self.show(refresh_enabled=True)
        if problem is None:
            self.voices = dict(voices)
            if not voices:
                problem = "This ElevenLabs account has no voices to list."
        self.show(voice_note=f"{problem} Your current voice is unchanged." if problem else "")
        self.show_voice()

    def latest_voice_options(self):
        current = self.current_voice()
        options = label_voices(self.voices or {})
        if current not in options.values():
            suffix = " (not in your voice list)" if self.voices else ""
            options = {current + suffix: current, **options}
        return options

    def show_voice(self):
        """Match the voice list, the chosen voice and the last-audio label to the voice in use and the known names."""
        current = self.current_voice()
        options = self.latest_voice_options()
        self.show(voice_options=[{"id": voice, "label": label} for label, voice in options.items()],
                  voice_choice=next(label for label, voice in options.items() if voice == current))
        if self.spoken_voice_id is None:
            self.show(spoken_voice="No audio played yet")
        else:
            self.show(spoken_voice=f"Last audio voice: {self.voice_name(self.spoken_voice_id) or self.spoken_voice_id}")

    def choose_voice(self, candidate):
        """Use and save the voice with this ID, picked from the list, and nothing else."""
        candidate = candidate.strip() if isinstance(candidate, str) else ""
        if not candidate or candidate == self.current_voice():
            self.show_voice()  # The row may have been labelled before the names loaded
            return
        try:
            # Start from the file, so that only the voice changes
            save_settings({**load_settings(), "voice": candidate})
        except (OSError, ValueError):
            self.show(voice_note="Could not save that voice, so the previous one is still in use.")
            self.show_voice()
            return
        self.saved["voice"] = candidate
        with self.voice_lock:
            self.voice_id = candidate
        self.show(voice=candidate, voice_note="Voice saved. It applies from the next reply.")
        self.show_voice()

    def show_devices(self):
        for direction, options, name in (
            ("input", self.inputs, "mic_name"), ("output", self.outputs, "speaker_name"),
        ):
            self.show(**{name: self.live_devices.get(direction) or self.saved_device(direction, options)})

    def saved_device(self, direction, options):
        identity = self.saved.get(direction)
        if identity is None:
            return self.default_devices.get(direction, "Windows default")
        available = any(index is not None and known == identity for index, known in options.values())
        return identity[0] if available else f"{identity[0]} (unavailable)"

    # Calls

    def start(self):
        if self.close_by is not None or not self.state["start_enabled"] or self.worker is not None or self.talk is not None:
            return
        if not self.key("openai") or not self.key("eleven"):
            self.show(settings_status="Enter both API keys and click Save settings.")
            self.open_settings()
            return
        config = dict(
            openai_key=self.key("openai"),
            eleven_key=self.key("eleven"),
            model=conversation_model(),
            input=next((index for index, identity in self.inputs.values() if identity == self.saved.get("input")), None),
            output=next((index for index, identity in self.outputs.values() if identity == self.saved.get("output")), None),
            input_identity=self.saved.get("input"), output_identity=self.saved.get("output"),
            memory=self.memory,
        )
        previous = self.reading
        self.stop_reading()
        self.unsent = self.unsent_reason = ""
        self.show(memory_note="", model=config["model"])
        # Settings saved from here on apply to the next call, so hold what this one uses
        self.live_devices = {"input": self.state["mic_name"], "output": self.state["speaker_name"]}
        self.spoken_voice_id = None
        self.show(spoken_voice="No audio played yet")
        self.stop.clear()
        self.commands = queue.SimpleQueue()
        self.call_number += 1
        self.show(replay_enabled=False, start_enabled=False, stop_enabled=True, interrupt_enabled=True)
        self.worker = threading.Thread(target=self.run, args=(config,), daemon=True)
        if previous is not None:
            self.worker = threading.Thread(target=self.run_after, args=(previous, config), daemon=True)
        self.worker.start()
        self.show_talk()

    def run_after(self, reading, config):
        reading.thread.join(CLOSE_TIMEOUT)  # So two threads don't open and close audio devices at once
        self.run(config)

    def run(self, config):
        import sounddevice as sd
        from websockets.exceptions import ConnectionClosedError, InvalidStatus, WebSocketException

        async def attempt(voice_session):
            session = asyncio.create_task(voice_session.run())
            try:
                while not self.stop.is_set() and not session.done():
                    await asyncio.wait({session}, timeout=0.05)
                if session.done():
                    session.result()
            finally:
                session.cancel()
                await asyncio.gather(session, return_exceptions=True)

        async def call():
            for index in range(2):
                voice_session = VoiceSession(config, self.events, self.stop, self.commands, self.current_voice)
                try:
                    await attempt(voice_session)
                    return
                except (OSError, ConnectionClosedError) as error:
                    if self.stop.is_set():
                        return
                    if index or not should_reconnect(error):
                        raise
                    config["completed_reply"] = voice_session.completed_reply
                    config["reconnected"] = True
                    self.events.put(("reconnecting", None))
                    LOG.info("Reconnecting OpenAI with a fresh conversation: %s", failure_details(error))

        LOG.info("Call started")
        try:
            asyncio.run(call())
        except InvalidStatus as error:
            log_exception("Call", error)
            LOG.warning("OpenAI connection rejected: %s", failure_details(error))
            self.events.put(("status", f"OpenAI refused the connection (HTTP {error.response.status_code}). Check your API credentials and model access."))
        except ConnectionClosedError as error:
            log_exception("Call", error)
            LOG.warning("OpenAI connection closed: %s", failure_details(error))
            reason = error.rcvd.reason if error.rcvd else ""
            self.events.put(("status", session_error({"code": reason})))
        except ConversationDisconnected:
            self.events.put(("status", "The conversation disconnected. Press Start to begin a fresh call."))
        except sd.PortAudioError:
            LOG.warning("Selected audio devices could not be opened")
            self.events.put(("status", "Could not open the selected devices at 24 kHz. Try another device or Windows audio driver."))
        except RuntimeError as error:
            log_exception("Call", error)
            LOG.warning("Call stopped with a runtime error: %s", failure_details(error))
            self.events.put(("status", str(error)))
        except (OSError, TimeoutError, WebSocketException) as error:
            log_exception("Call", error)
            LOG.warning("Voice connection failed: %s", failure_details(error))
            self.events.put(("status", "Voice connection failed. Check the network and try again."))
        except Exception as error:
            log_exception("Call", error)
            LOG.warning("Call ended unexpectedly: %s", failure_details(error))
            self.events.put(("status", "The call ended unexpectedly. Restart the call to retry."))
        finally:
            LOG.info("Call ended")
            self.events.put(("ended", None))

    def stop_call(self):
        if self.close_by is not None or not self.state["stop_enabled"]:
            return
        self.stop.set()
        self.show(status="Stopping…")

    def interrupt(self):
        if self.close_by is not None or not self.state["interrupt_enabled"]:
            return
        if self.worker is not None:
            self.commands.put(("interrupt", None))
        elif self.talk is not None:
            self.cancel_talk("Canceled. Nothing was sent.")
        elif self.reading is not None:
            self.stop_reading()

    def replay(self):
        if self.close_by is not None or not self.state["replay_enabled"]:
            return
        if self.worker is not None:
            self.commands.put(("replay", None))
        elif self.agent_reply and self.talk is None and (self.reading is None or self.reading.stop.is_set()):
            self.waiting = self.waiting or self.agent_reply
            self.read_next()

    def microphone_token(self):
        """Names the call that is on, if its microphone can be reconnected now."""
        if self.close_by is None and self.worker is not None and self.state["reconnect_enabled"]:
            return self.call_number
        return None

    def reconnect_microphone(self, token, device):
        """Use this (index, identity), or None for the Windows default, in the call the token names."""
        if (self.close_by is None and token == self.call_number and self.worker is not None
                and not self.stop.is_set()):
            self.commands.put(("microphone", device))

    # Talking to the agent

    def can_talk(self):
        return self.agent is not None and self.worker is None and self.talk is None and self.close_by is None

    def press_talk(self):
        if self.talk is not None:
            self.send_talk()
        elif time.monotonic() - self.talk_ended >= DOUBLE_CLICK:
            self.start_talk()

    def start_talk(self):
        """Listen to the microphone for the agent that is on."""
        if not self.can_talk():
            return
        key = self.key("openai")
        if not key:
            self.show(settings_status="Enter your OpenAI API key and click Save settings.")
            self.open_settings()
            return
        previous = self.reading
        self.stop_reading()
        self.unsent = self.unsent_reason = ""
        self.talk = Talk(self.agent, key, self.saved.get("input"), self.events, previous and previous.thread)
        self.show(status="Turning on the microphone…")
        self.show_talk()
        self.talk.thread.start()

    def send_talk(self):
        if self.close_by is None and self.talk is not None:
            self.talk.finish()  # Does nothing unless it is recording
            self.show_talk()

    def cancel_talk(self, why):
        if self.talk.cancel():
            self.show(status=why)
            self.unsent_reason = why
            self.show_talk()
            if self.talk.microphone_off.is_set():
                self.end_talk()  # Or else once it is off

    def agent_left(self, recording, writing):
        """Keep a message from reaching an agent that is no longer the one that is on."""
        if self.talk is not None and self.talk.phase == "recording":
            self.cancel_talk(recording)
        elif self.talk is not None:
            self.talk.hold(writing)

    def talk_event(self, name, value):
        if name == "listening" and self.talk.phase == "recording":
            self.show(status=f"Listening to you for {self.talk.name}. Click Send when you are done.")
        elif name == "closed":
            self.show_microphone_off()
            if self.talk.phase == "writing":
                self.show(status="Turning your words into text…")
        elif name == "sending":
            self.show(status=f"Sending to {self.talk.name}…")
        elif name == "ended":
            if value is not None:
                status, words, sent = value
                self.show(status=status)
                if words:
                    self.show(reply=f"You: {words}" if sent else words)
                if not sent:
                    self.unsent, self.unsent_reason, self.unsent_for = words, status, self.talk.terminal
            self.end_talk()
            return
        self.show_talk()

    def end_talk(self):
        self.talk = None
        self.talk_ended = time.monotonic()
        self.show_microphone_off()
        self.show(start_enabled=True, interrupt_enabled=False, replay_enabled=bool(self.agent_reply))
        self.show_talk()
        self.read_next()
        if self.waiting is None and not self.unsent:
            self.unsent_reason = ""  # Only for a reply that would have replaced it at once

    def show_talk(self):
        """Match the buttons to the message being recorded or sent, if any."""
        phase = self.talk and self.talk.phase
        self.show(talk_label="Send" if phase == "recording" else "Talk to agent",
                  talk_enabled=phase == "recording" or self.can_talk())
        if phase is not None:
            self.show(start_enabled=False, replay_enabled=False, interrupt_enabled=phase in ("recording", "writing"))

    def show_microphone_off(self):
        self.live_devices = {}
        self.show_devices()
        self.show(mic_status="Mic idle", meter=0)

    # Herdr

    def button_states(self):
        """Which buttons work now, for Herdr. Talk and Send are separate there, so a late click can't do the opposite."""
        return {**{name: self.state[f"{name}_enabled"] for name in ("start", "stop", "interrupt", "replay")},
                "talk": self.can_talk(), "send": self.talk is not None and self.talk.phase == "recording"}

    def press_from_herdr(self, name):
        {"start": self.start, "stop": self.stop_call, "interrupt": self.interrupt, "replay": self.replay,
         "talk": self.start_talk, "send": self.send_talk}[name]()  # Each does nothing if its button is disabled
        if name in ("start", "talk") and self.worker is None and self.talk is None:
            self.bring_forward()  # A key is missing, and Settings says so

    def watch_agent(self):
        """Follow the agent chosen in Herdr, and pick up its replies and the buttons pressed there.

        The window calls this every AGENT_POLL milliseconds."""
        try:
            agent = agent_voice.read_agent()
        except OSError:
            return  # The file is being changed, so look again next time
        if agent != self.agent:
            if (agent or {}).get("terminal") != (self.agent or {}).get("terminal"):
                self.waiting = None
                self.stop_reading()
                if agent is not None and agent["terminal"] != self.unsent_for:
                    self.unsent = self.unsent_reason = ""  # Not above another agent's replies
                if agent is None and self.ended_agent == self.agent["terminal"]:
                    self.agent_left(AGENT_ENDED, GONE)
                elif agent is None:
                    self.agent_left("The agent's voice was turned off, so nothing was sent.", TURNED_OFF)
                else:
                    self.agent_left("The voice was switched to another agent, so nothing was sent.", SWITCHED)
                self.ended_agent = None
                self.next_check = time.monotonic() + AGENT_CHECK
                agent_voice.take_presses(None)  # Also any from before this window was ready
            if agent is None and self.worker is not None and self.close_by is None:
                # Herdr's Stop button goes away with the voice, so show the one here
                self.show(status="Agent voice is off, but this call is still on. Press Stop to end it.")
                self.bring_forward()
            self.agent = agent
            self.show(agent_name=f"{agent['name']} ({agent['terminal']})" if agent else "Off")
            self.show_talk()
        recording_since = self.talk.started if self.talk is not None and self.talk.phase == "recording" else None
        for name in agent_voice.take_presses(agent["terminal"] if agent and self.close_by is None else None,
                                             recording_since):
            self.press_from_herdr(name)
        reply = agent_voice.take_replies(agent and agent["terminal"])
        if agent is not None and reply is not None:
            self.waiting = reply
            self.read_next()
        try:
            agent_voice.publish_controls(self.button_states() if agent else None)
        except OSError:
            pass  # Tried again next time
        if agent is not None and not self.checking and time.monotonic() >= self.next_check:
            self.checking = True
            threading.Thread(target=self.check_agent, args=(agent["terminal"],), daemon=True).start()

    def check_agent(self, terminal):
        gone = False
        try:
            if agent_voice.agent_gone(terminal):
                self.ended_agent = terminal  # First, because the window may see that it is off before the event below
                gone = agent_voice.turn_off(terminal)
                if not gone:
                    self.ended_agent = None
        except OSError as error:
            log_exception("Agent check", error)
        finally:
            self.events.put(("agent_checked", gone))

    # Reading agent replies

    def read_next(self):
        """Read the newest waiting agent reply, unless a call, a message or another reading is on."""
        if (self.waiting is None or self.worker is not None or self.talk is not None or self.reading is not None
                or self.close_by is not None):
            return
        self.agent_reply, self.waiting = self.waiting, None
        # Words that weren't sent stay above it to copy, with the reason, since the status line moves on
        self.show(reply="\n\n".join(filter(None, [self.unsent_reason, self.unsent, self.agent_reply])))
        if not self.unsent:
            self.unsent_reason = ""
        self.show_reading(False)
        text = agent_voice.speech_text(self.agent_reply)
        key = self.key("eleven")
        if not text:
            self.show(status="The agent's reply has nothing to read aloud. It is available as text.")
            return
        if not key:
            self.show(status="Add an ElevenLabs key in Settings to hear agent replies. The reply is available as text.")
            return
        config = dict(
            input=None, eleven_key=key, openai_key=self.key("openai"), private=True,
            output=next((index for index, identity in self.outputs.values() if identity == self.saved.get("output")), None),
            output_identity=self.saved.get("output"),
        )
        self.reading = Reading(text, config, self.events, self.current_voice)
        self.show_reading(True)
        self.show(status="Reading the agent's reply…")
        self.reading.thread.start()

    def stop_reading(self):
        """Silence the reading now. Its thread finishes shortly after and then sends "ended"."""
        if self.reading is not None and not self.reading.stop.is_set():
            self.reading.cut()
            self.show_reading(False)
            self.show(status="Ready")

    def show_reading(self, on):
        self.show(interrupt_enabled=on, replay_enabled=bool(self.agent_reply) and not on)
        if not on:
            self.live_devices = {}
            self.show_devices()
            self.show(speaker_status="Speaker idle")

    # Events and closing

    def poll(self):
        """Handle what the background threads reported. The window calls this every 30 milliseconds."""
        for _ in range(200):
            try:
                name, value = self.events.get_nowait()
            except queue.Empty:
                break
            if name == "reading":
                reading, (name, value) = value
                if name == "ended":
                    if not reading.stop.is_set():
                        self.show_reading(False)
                    self.reading = None
                    self.read_next()
                    continue
                if reading.stop.is_set():
                    continue
            if name == "talk":
                talk, (name, value) = value
                if talk is not self.talk:
                    continue  # A canceled one that finished later
                if name not in ("device", "microphone", "meter"):
                    self.talk_event(name, value)
                    continue
            if name == "status":
                self.show(status=value)
            elif name == "reconnecting":
                self.show(status="Connection dropped. Reconnecting…", mic_status="Mic idle",
                          speaker_status="Speaker idle", reconnect_enabled=False, replay_enabled=False, meter=0)
            elif name == "microphone":
                self.show(
                    mic_status="Mic active" if value else "Waiting for mic audio" if value is None else "Mic disconnected · retrying",
                    reconnect_enabled=self.talk is None,
                )
                if not value:
                    self.show(meter=0)
            elif name == "speaker":
                self.show(speaker_status="Speaker active" if value else "Speaker disconnected · retrying")
            elif name == "reply_complete":
                self.show(replay_enabled=True)
            elif name == "spoken_voice":
                self.spoken_voice_id = value
                self.show_voice()
            elif name == "voices":
                self.voices_loaded(*value)
            elif name == "key_test":
                test, service, result = value
                if test == self.key_test:
                    self.show_key_test(service, result)
            elif name == "device":
                direction, label = value
                self.live_devices[direction] = label
                self.show_devices()
            elif name == "agent_checked":
                self.checking = False
                self.next_check = time.monotonic() + AGENT_CHECK
                if value and self.talk is not None:
                    self.agent_left(AGENT_ENDED, GONE)
                elif value and self.worker is None and self.state["status"] != AGENT_ENDED:  # Which says more
                    self.show(status="The agent is no longer running, so its voice is off.")
            elif name == "memory":
                self.show(memory_note=value)
            elif name == "meter":
                self.show(meter=value)
            elif name == "reply_start":
                self.show(replay_enabled=False, reply="")
            elif name == "text":
                self.state["reply"] += value
                self.changed("reply_append", value)
            elif name == "ended":
                self.worker = None
                self.live_devices = {}
                self.show_devices()
                self.show(start_enabled=True, stop_enabled=False, interrupt_enabled=False,
                          replay_enabled=bool(self.agent_reply), reconnect_enabled=False,
                          mic_status="Mic idle", speaker_status="Speaker idle", meter=0)
                self.show_talk()
                if self.stop.is_set():
                    self.show(status="Call ended")
                self.read_next()

    def close(self):
        """Stop everything. Returns False while something is still ending, so call again shortly."""
        if self.close_by is None:
            self.close_by = time.monotonic() + CLOSE_TIMEOUT
        self.stop.set()
        if self.talk is not None:
            self.talk.cancel()
        self.stop_reading()
        if self.worker is not None:
            self.show(status="Stopping…")
            return False
        return not (time.monotonic() < self.close_by and (
            self.reading is not None or self.talk is not None and not self.talk.microphone_off.is_set()))


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # The redirect is then an error, and the key goes nowhere else


def check_openai_key(key):
    """Return what to say about this key. Blocks, so call it off the main thread."""
    request = urllib.request.Request(OPENAI_MODELS_URL)
    request.add_unredirected_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.build_opener(NoRedirects).open(request, timeout=KEY_TEST_TIMEOUT) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        error.close()
        status = error.code
    except (OSError, http.client.HTTPException) as error:
        LOG.warning("Key test failed: service=openai type=%s", type(error).__name__)
        return "Could not be reached. Check the network and try again."
    if status != 200:
        LOG.warning("Key test refused: service=openai http=%s", status)
    return {200: "The key works.", 401: "The key was refused.",
            403: "The key is valid but may lack permissions, so try a call."}.get(
        status, f"Unexpected answer (HTTP {status}). Try again later.")


def check_eleven_key(key):
    """Return what to say about this key. Blocks, so call it off the main thread."""
    try:
        list_voices(key, open_url=urllib.request.build_opener(NoRedirects).open)
    except VoiceListError as error:
        cause = error.__cause__ or error
        status = cause.code if isinstance(cause, urllib.error.HTTPError) else None
        LOG.warning("Key test failed: service=eleven type=%s http=%s", type(cause).__name__, status)
        if status is not None and 300 <= status < 400:
            return f"Unexpected answer (HTTP {status}). Try again later."
        return str(error)
    return "The key works."


def label_voices(voices):
    """Map a unique dropdown label to each voice ID, adding part of the ID where names repeat."""
    names = Counter(name.casefold() for name in voices.values())
    options = {}
    for voice, name in voices.items():
        label = name if names[name.casefold()] == 1 else f"{name} · {voice[:6]}"
        options[label if label not in options else f"{name} · {voice}"] = voice
    return options


def should_reconnect(error):
    from websockets.exceptions import ConnectionClosedError

    if isinstance(error, ConnectionClosedError):
        return error.rcvd is None or error.rcvd.code in {1001, 1011, 1012, 1013, 1014}
    return isinstance(error, OSError) and not isinstance(error, PermissionError)
