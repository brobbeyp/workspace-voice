"""Native Windows UI for Workspace Voice."""

import asyncio
from collections import Counter
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import agent_voice
from diagnostics import (LOG, LOG_PATH, configure_logging, failure_details,
                         install_hooks, log_exception)
from memory import MemoryStore
from settings import load_settings, save_settings
from talk import GONE, SWITCHED, TURNED_OFF, Talk
from voice import (SPEECH_MODEL, ConversationDisconnected, VoiceListError, VoiceSession,
                   conversation_model, device_label, list_voices, session_error)


AGENT_POLL = 200  # Milliseconds between looks for a new agent reply
AGENT_CHECK = 10  # Seconds between checks that the agent is still there
SPEAKER_TAIL = 0.5  # Seconds the speakers stay open to play what the sound driver still holds
DOUBLE_CLICK = 0.5  # Seconds after a message ends in which a click on Talk is still meant for Send
CLOSE_TIMEOUT = 3  # Longest the window or a new call waits for a cut reading to end

AGENT_ENDED = "The agent is no longer running, so nothing was sent."


class Reading:
    """Reads one agent reply aloud in its own thread. Its events reach the window as ("reading", (self, event))."""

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


class App:
    def __init__(self, root, devices, host_apis, default_devices=None):
        self.root = root
        self.worker = None
        self.events = queue.SimpleQueue()
        self.stop = threading.Event()
        self.commands = queue.SimpleQueue()
        self.voice_lock = threading.Lock()
        self.status = tk.StringVar(value="Ready to start")
        try:
            self.saved = load_settings()
        except (OSError, ValueError):
            self.saved = {}
            self.status.set("Saved settings could not be loaded. Open Settings to set them again.")
        # Load API keys from environment variables first, then fall back to saved settings
        self.saved["openai_key"] = os.getenv("OPENAI_API_KEY", self.saved.get("openai_key", ""))
        self.saved["eleven_key"] = os.getenv("ELEVEN_LABS_API_KEY", self.saved.get("eleven_key", ""))
        # The voice comes from Settings only, so a saved choice survives restarts
        self.saved["voice"] = self.saved.get("voice") or "nCS9KsZnxxk2JLwnb4tJ"
        self.voice_id = self.saved["voice"]
        self.voice = tk.StringVar(value=self.voice_id)
        self.openai_key = tk.StringVar(value=self.saved["openai_key"])
        self.eleven_key = tk.StringVar(value=self.saved["eleven_key"])
        self.voices = None  # Voice ID to name, once ElevenLabs has listed them
        self.voice_options = {}  # Dropdown label to voice ID, as last opened
        self.voice_request = 0
        self.voice_choice = tk.StringVar()
        self.voice_note = tk.StringVar()
        self.default_devices = default_devices or {}
        self.live_devices = {}  # What the current call is really using
        self.model = tk.StringVar(value=conversation_model())
        self.speech_model = tk.StringVar(value=SPEECH_MODEL)
        self.mic_name = tk.StringVar()
        self.speaker_name = tk.StringVar()
        self.spoken_voice_id = None
        self.spoken_voice = tk.StringVar(value="No audio played yet")
        self.agent = None  # The Herdr agent whose replies are read aloud
        self.agent_name = tk.StringVar(value="Off")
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
        self.memory_note = tk.StringVar()
        self.mic_status = tk.StringVar(value="Mic idle")
        self.speaker_status = tk.StringVar(value="Speaker idle")
        root.title("Workspace Voice")
        root.minsize(660, 430)  # "Mic disconnected · retrying" needs 655 at 100% scaling
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True)
        panel = ttk.Frame(self.tabs, padding=18)
        self.settings_tab = settings_panel = ttk.Frame(self.tabs, padding=18)
        self.tabs.add(panel, text="Call")
        self.tabs.add(settings_panel, text="Settings")
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(8, weight=1)
        settings_panel.columnconfigure(1, weight=1)
        self.settings_status = tk.StringVar()
        self.entry(settings_panel, 0, "OpenAI API key", self.openai_key, show="•")
        self.entry(settings_panel, 1, "ElevenLabs API key", self.eleven_key, show="•")
        self.entry(settings_panel, 2, "ElevenLabs voice ID", self.voice)
        self.input, self.inputs = self.device_picker(
            settings_panel, 3, "Microphone", devices, host_apis, "max_input_channels", self.saved.get("input"))
        self.output, self.outputs = self.device_picker(
            settings_panel, 4, "Speakers", devices, host_apis, "max_output_channels", self.saved.get("output"))
        ttk.Button(settings_panel, text="Save settings", command=self.apply_settings).grid(
            row=5, column=1, sticky="e", pady=(12, 0))
        ttk.Button(settings_panel, text="Open diagnostic log", command=self.open_log).grid(
            row=5, column=0, sticky="w", pady=(12, 0))
        ttk.Label(settings_panel, textvariable=self.settings_status, wraplength=510).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(7, 0))

        ttk.Label(panel, text="Voice").grid(row=0, column=0, sticky="w", padx=(0, 12), pady=3)
        self.voice_picker = ttk.Combobox(panel, textvariable=self.voice_choice, state="readonly",
                                         postcommand=self.fill_voice_picker)
        self.voice_picker.grid(row=0, column=1, sticky="ew")
        self.voice_picker.bind("<<ComboboxSelected>>", self.choose_voice)
        # Scrolling over the box would otherwise change and save the voice by accident
        self.voice_picker.bind("<MouseWheel>", lambda event: "break")
        self.refresh_button = ttk.Button(panel, text="Refresh", command=self.load_voices)
        self.refresh_button.grid(row=0, column=2, sticky="e", padx=(8, 0))
        self.voice_note_label = self.wrapped_label(panel, self.voice_note)
        self.voice_note_label.grid(row=1, column=1, columnspan=2, sticky="ew")
        for row, label, variable in (
            (2, "Conversation model", self.model),
            (3, "Speech model", self.speech_model),
            (4, "Microphone", self.mic_name),
            (5, "Speakers", self.speaker_name),
            (6, "Agent voice", self.agent_name),
        ):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="nw", padx=(0, 12), pady=3)
            self.wrapped_label(panel, variable).grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)

        ttk.Label(panel, text="Reply").grid(row=7, column=0, sticky="w", pady=(9, 0))
        ttk.Label(panel, textvariable=self.spoken_voice).grid(row=7, column=1, columnspan=2, sticky="e", pady=(9, 0))
        self.reply = tk.Text(panel, height=8, wrap="word", state="disabled")
        self.reply.grid(row=8, column=0, columnspan=3, sticky="nsew")

        controls = ttk.Frame(panel)
        controls.grid(row=9, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.start_button = ttk.Button(controls, text="Start", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="Stop", command=self.stop_call, state="disabled")
        self.stop_button.pack(side="left", padx=5)
        self.cut_button = ttk.Button(controls, text="Interrupt", command=self.interrupt, state="disabled")
        self.cut_button.pack(side="left")
        self.replay_button = ttk.Button(controls, text="Replay reply", command=self.replay, state="disabled")
        self.replay_button.pack(side="left", padx=5)
        self.talk_button = ttk.Button(controls, text="Talk to agent", width=13, command=self.press_talk, state="disabled")
        self.talk_button.pack(side="left")
        self.controls = {"start": self.start_button, "stop": self.stop_button,  # Also pressed from Herdr
                         "interrupt": self.cut_button, "replay": self.replay_button}
        self.meter = ttk.Progressbar(controls, maximum=1, length=45)
        self.meter.pack(side="right", fill="x", expand=True)  # As wide as the window allows
        ttk.Label(controls, textvariable=self.mic_status).pack(side="right", padx=5)
        self.wrapped_label(panel, self.status).grid(row=10, column=0, columnspan=3, sticky="ew", pady=(7, 0))
        self.mic_button = ttk.Button(panel, text="Reconnect microphone", command=self.choose_microphone, state="disabled")
        self.mic_button.grid(row=11, column=0, columnspan=2, sticky="w")
        ttk.Label(panel, textvariable=self.speaker_status).grid(row=11, column=1, columnspan=2, sticky="e")
        self.memory_button = ttk.Button(panel, text="Open memory", command=self.open_memory)
        self.memory_button.grid(row=12, column=0, sticky="nw", pady=(5, 0))
        self.wrapped_label(panel, self.memory_note).grid(
            row=12, column=1, columnspan=2, sticky="ew", padx=(8, 0), pady=(5, 0))
        self.show_devices()
        self.load_voices()
        root.after(30, self.poll)

    def wrapped_label(self, panel, variable):
        """A label that wraps long text to its own width instead of widening the window."""
        label = ttk.Label(panel, textvariable=variable, wraplength=380)
        label.bind("<Configure>", lambda event: label.configure(wraplength=max(event.width, 100)))
        return label

    def entry(self, panel, row, label, variable, **kwargs):
        ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
        ttk.Entry(panel, textvariable=variable, **kwargs).grid(row=row, column=1, sticky="ew")

    def device_picker(self, panel, row, label, devices, host_apis, capability, saved):
        options = {"Windows default": (None, None)}
        for index, device in enumerate(devices):
            if device[capability]:
                host = host_apis[device["hostapi"]]["name"]
                options[f"{device['name']} · {host} ({index})"] = (index, [device["name"], host])
        selected = next((name for name, (_, identity) in options.items() if identity == saved), None)
        if selected is None:
            selected = f"{saved[0]} · {saved[1]} (unavailable)"
            options[selected] = (None, saved)
            notice = "A saved audio device is unavailable. Reconnect it or choose Windows default."
            self.settings_status.set(notice)
            if self.status.get() == "Ready to start":
                self.status.set(notice)
        selection = tk.StringVar(value=selected or "Windows default")
        ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", pady=3)
        ttk.Combobox(panel, textvariable=selection, values=list(options), state="readonly").grid(row=row, column=1, sticky="ew")
        return selection, options

    def apply_settings(self):
        candidate = self.voice.get().strip()
        if not candidate:
            self.settings_status.set("Enter an ElevenLabs voice ID.")
            return
        updated = {
            "openai_key": self.openai_key.get().strip(),
            "eleven_key": self.eleven_key.get().strip(),
            "voice": candidate,
            "input": self.inputs[self.input.get()][1],
            "output": self.outputs[self.output.get()][1],
        }
        try:
            save_settings(updated)
        except OSError:
            self.settings_status.set("Could not save settings securely. Your previous settings are still in use.")
            return
        previous_key = self.eleven_key_in_use()
        self.saved = updated
        with self.voice_lock:
            self.voice_id = candidate
        self.voice.set(candidate)
        self.show_devices()
        if self.eleven_key_in_use() != previous_key:
            self.voices = None  # These belong to the previous key's account
            self.load_voices()
        else:
            self.show_voice()
        self.settings_status.set("Settings saved. Voice applies to the next reply. Keys and devices apply to the next call.")
        if self.worker is None and self.talk is None:
            self.status.set("Settings saved")

    def current_voice(self):
        with self.voice_lock:
            return self.voice_id

    def eleven_key_in_use(self):
        return os.getenv("ELEVEN_LABS_API_KEY", self.saved["eleven_key"])

    def voice_name(self, voice):
        return (self.voices or {}).get(voice)

    def load_voices(self):
        """List the account's voices in the background. This never changes the chosen voice."""
        self.voice_request += 1
        request = self.voice_request
        key = self.eleven_key_in_use()
        self.refresh_button.configure(state="disabled")
        self.set_voice_note("Loading voices…")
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
        self.refresh_button.configure(state="normal")
        if problem is None:
            self.voices = dict(voices)
            if not voices:
                problem = "This ElevenLabs account has no voices to list."
        self.set_voice_note(f"{problem} Your current voice is unchanged." if problem else "")
        self.show_voice()

    def set_voice_note(self, text):
        self.voice_note.set(text)
        if text:
            self.voice_note_label.grid()
        else:
            self.voice_note_label.grid_remove()

    def latest_voice_options(self):
        current = self.current_voice()
        options = label_voices(self.voices or {})
        if current not in options.values():
            suffix = " (not in your voice list)" if self.voices else ""
            options = {current + suffix: current, **options}
        return options

    def fill_voice_picker(self):
        """Fill the dropdown only as it opens. Tk selects by row number, so changing the
        values under an open list would make a click pick a different voice."""
        self.voice_options = self.latest_voice_options()
        self.voice_picker.configure(values=list(self.voice_options))

    def show_voice(self):
        """Match the closed dropdown and the last-audio label to the voice in use and the known names."""
        current = self.current_voice()
        self.voice_choice.set(next(label for label, voice in self.latest_voice_options().items() if voice == current))
        if self.spoken_voice_id is None:
            self.spoken_voice.set("No audio played yet")
        else:
            self.spoken_voice.set(f"Last audio voice: {self.voice_name(self.spoken_voice_id) or self.spoken_voice_id}")

    def choose_voice(self, event=None):
        candidate = self.voice_options[self.voice_choice.get()]
        self.voice_picker.selection_clear()
        if candidate == self.current_voice():
            self.show_voice()  # The row may have been labelled before the names loaded
            return
        try:
            # Start from the file, not self.saved, which can hold keys that came from the environment
            save_settings({**load_settings(), "voice": candidate})
        except (OSError, ValueError):
            self.set_voice_note("Could not save that voice, so the previous one is still in use.")
            self.show_voice()
            return
        self.saved["voice"] = candidate
        with self.voice_lock:
            self.voice_id = candidate
        self.voice.set(candidate)
        self.set_voice_note("Voice saved. It applies from the next reply.")
        self.show_voice()

    def show_devices(self):
        for direction, options, variable in (
            ("input", self.inputs, self.mic_name), ("output", self.outputs, self.speaker_name),
        ):
            variable.set(self.live_devices.get(direction) or self.saved_device(direction, options))

    def saved_device(self, direction, options):
        identity = self.saved.get(direction)
        if identity is None:
            return self.default_devices.get(direction, "Windows default")
        available = any(index is not None and known == identity for index, known in options.values())
        return identity[0] if available else f"{identity[0]} (unavailable)"

    def openai_key_in_use(self):
        return os.getenv("OPENAI_API_KEY", self.saved["openai_key"])

    def start(self):
        if self.worker is not None or self.talk is not None:
            return
        if not self.saved["openai_key"] or not self.saved["eleven_key"]:
            self.settings_status.set("Enter both API keys and click Save settings.")
            self.tabs.select(self.settings_tab)
            return
        config = dict(
            openai_key=self.openai_key_in_use(),
            eleven_key=self.eleven_key_in_use(),
            model=conversation_model(),
            input=next((index for index, identity in self.inputs.values() if identity == self.saved.get("input")), None),
            output=next((index for index, identity in self.outputs.values() if identity == self.saved.get("output")), None),
            input_identity=self.saved.get("input"), output_identity=self.saved.get("output"),
            memory=self.memory,
        )
        previous = self.reading
        self.stop_reading()
        self.unsent = self.unsent_reason = ""
        self.memory_note.set("")
        self.model.set(config["model"])
        # Settings saved from here on apply to the next call, so hold what this one uses
        self.live_devices = {"input": self.mic_name.get(), "output": self.speaker_name.get()}
        self.spoken_voice_id = None
        self.spoken_voice.set("No audio played yet")
        self.stop.clear()
        self.commands = queue.SimpleQueue()
        self.replay_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.cut_button.configure(state="normal")
        self.worker = threading.Thread(target=self.run, args=(config,), daemon=True)
        if previous is not None:
            self.worker = threading.Thread(target=self.run_after, args=(previous, config), daemon=True)
        self.worker.start()
        self.show_talk()

    def open_log(self):
        try:
            os.startfile(LOG_PATH)
        except OSError:
            messagebox.showwarning("Workspace Voice", "The local diagnostic log is unavailable.")

    def open_memory(self):
        try:
            self.memory.create()
            subprocess.Popen(["notepad.exe", str(self.memory.path)])
        except OSError:
            messagebox.showwarning("Workspace Voice", "The memory file could not be opened.")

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
        self.stop.set()
        self.status.set("Stopping…")

    def interrupt(self):
        if self.worker is not None:
            self.commands.put(("interrupt", None))
        elif self.talk is not None:
            self.cancel_talk("Canceled. Nothing was sent.")
        elif self.reading is not None:
            self.stop_reading()

    def replay(self):
        if self.worker is not None:
            self.commands.put(("replay", None))
        elif self.agent_reply and self.talk is None and (self.reading is None or self.reading.stop.is_set()):
            self.waiting = self.waiting or self.agent_reply
            self.read_next()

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
        key = self.openai_key_in_use()
        if not key:
            self.settings_status.set("Enter your OpenAI API key and click Save settings.")
            self.tabs.select(self.settings_tab)
            return
        previous = self.reading
        self.stop_reading()
        self.unsent = self.unsent_reason = ""
        self.talk = Talk(self.agent, key, self.saved.get("input"), self.events, previous and previous.thread)
        self.status.set("Turning on the microphone…")
        self.show_talk()
        self.talk.thread.start()

    def send_talk(self):
        if self.talk is not None:
            self.talk.finish()  # Does nothing unless it is recording
            self.show_talk()

    def cancel_talk(self, why):
        if self.talk.cancel():
            self.status.set(why)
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
            self.status.set(f"Listening to you for {self.talk.name}. Click Send when you are done.")
        elif name == "closed":
            self.show_microphone_off()
            if self.talk.phase == "writing":
                self.status.set("Turning your words into text…")
        elif name == "sending":
            self.status.set(f"Sending to {self.talk.name}…")
        elif name == "ended":
            if value is not None:
                status, words, sent = value
                self.status.set(status)
                if words:
                    self.show_text(f"You: {words}" if sent else words)
                if not sent:
                    self.unsent, self.unsent_reason, self.unsent_for = words, status, self.talk.terminal
            self.end_talk()
            return
        self.show_talk()

    def end_talk(self):
        self.talk = None
        self.talk_ended = time.monotonic()
        self.show_microphone_off()
        self.start_button.configure(state="normal")
        self.cut_button.configure(state="disabled")
        self.replay_button.configure(state="normal" if self.agent_reply else "disabled")
        self.show_talk()
        self.read_next()
        if self.waiting is None and not self.unsent:
            self.unsent_reason = ""  # Only for a reply that would have replaced it at once

    def show_talk(self):
        """Match the buttons to the message being recorded or sent, if any."""
        phase = self.talk and self.talk.phase
        self.talk_button.configure(text="Send" if phase == "recording" else "Talk to agent",
                                   state="normal" if phase == "recording" or self.can_talk() else "disabled")
        if phase is not None:
            self.start_button.configure(state="disabled")
            self.replay_button.configure(state="disabled")
            self.cut_button.configure(state="normal" if phase in ("recording", "writing") else "disabled")

    def show_microphone_off(self):
        self.live_devices = {}
        self.show_devices()
        self.mic_status.set("Mic idle")
        self.meter["value"] = 0

    def button_states(self):
        """Which buttons work now, for Herdr. Talk and Send are separate there, so a late click can't do the opposite."""
        return {**{name: button.instate(["!disabled"]) for name, button in self.controls.items()},
                "talk": self.can_talk(), "send": self.talk is not None and self.talk.phase == "recording"}

    def press_from_herdr(self, name):
        if name == "talk":
            self.start_talk()
        elif name == "send":
            self.send_talk()
        else:
            self.controls[name].invoke()  # Does nothing if the button is disabled
        if name in ("start", "talk") and self.worker is None and self.talk is None:
            agent_voice.show_window(0)  # A key is missing, and Settings says so

    def watch_agent(self):
        """Follow the agent chosen in Herdr, and pick up its replies and the buttons pressed there."""
        self.root.after(AGENT_POLL, self.watch_agent)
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
                self.status.set("Agent voice is off, but this call is still on. Press Stop to end it.")
                agent_voice.show_window(0)
            self.agent = agent
            self.agent_name.set(f"{agent['name']} ({agent['terminal']})" if agent else "Off")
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

    def read_next(self):
        """Read the newest waiting agent reply, unless a call, a message or another reading is on."""
        if (self.waiting is None or self.worker is not None or self.talk is not None or self.reading is not None
                or self.close_by is not None):
            return
        self.agent_reply, self.waiting = self.waiting, None
        # Words that weren't sent stay above it to copy, with the reason, since the status line moves on
        self.show_text("\n\n".join(filter(None, [self.unsent_reason, self.unsent, self.agent_reply])))
        if not self.unsent:
            self.unsent_reason = ""
        self.show_reading(False)
        text = agent_voice.speech_text(self.agent_reply)
        key = self.eleven_key_in_use()
        if not text:
            self.status.set("The agent's reply has nothing to read aloud. It is available as text.")
            return
        if not key:
            self.status.set("Add an ElevenLabs key in Settings to hear agent replies. The reply is available as text.")
            return
        config = dict(
            input=None, eleven_key=key, openai_key=self.saved["openai_key"], private=True,
            output=next((index for index, identity in self.outputs.values() if identity == self.saved.get("output")), None),
            output_identity=self.saved.get("output"),
        )
        self.reading = Reading(text, config, self.events, self.current_voice)
        self.show_reading(True)
        self.status.set("Reading the agent's reply…")
        self.reading.thread.start()

    def show_text(self, text):
        self.reply.configure(state="normal")
        self.reply.delete("1.0", "end")
        self.reply.insert("end", text)
        self.reply.configure(state="disabled")

    def stop_reading(self):
        """Silence the reading now. Its thread finishes shortly after and then sends "ended"."""
        if self.reading is not None and not self.reading.stop.is_set():
            self.reading.cut()
            self.show_reading(False)
            self.status.set("Ready")

    def show_reading(self, on):
        self.cut_button.configure(state="normal" if on else "disabled")
        self.replay_button.configure(state="normal" if self.agent_reply and not on else "disabled")
        if not on:
            self.live_devices = {}
            self.show_devices()
            self.speaker_status.set("Speaker idle")

    def choose_microphone(self):
        import sounddevice as sd

        commands = self.commands
        dialog = tk.Toplevel(self.root)
        dialog.title("Reconnect microphone")
        options = {"Windows default": None}
        try:
            for index, device in enumerate(sd.query_devices()):
                if device["max_input_channels"]:
                    host = sd.query_hostapis(device["hostapi"])["name"]
                    options[f"{device['name']} ({index})"] = (index, [device["name"], host])
        except sd.PortAudioError:
            LOG.warning("Microphone enumeration failed during recovery")
        selection = tk.StringVar(dialog, value="Windows default")
        ttk.Combobox(dialog, textvariable=selection, values=list(options), state="readonly", width=42).pack(padx=12, pady=8)

        def reconnect():
            if self.commands is commands and self.worker is not None and not self.stop.is_set():
                commands.put(("microphone", options[selection.get()]))
            dialog.destroy()

        ttk.Button(dialog, text="Connect", command=reconnect).pack(pady=(0, 8))

    def poll(self):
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
                self.status.set(value)
            elif name == "reconnecting":
                self.status.set("Connection dropped. Reconnecting…")
                self.mic_status.set("Mic idle")
                self.speaker_status.set("Speaker idle")
                self.mic_button.configure(state="disabled")
                self.replay_button.configure(state="disabled")
                self.meter["value"] = 0
            elif name == "microphone":
                self.mic_status.set(
                    "Mic active" if value else "Waiting for mic audio" if value is None else "Mic disconnected · retrying"
                )
                self.mic_button.configure(state="normal" if self.talk is None else "disabled")
                if not value:
                    self.meter["value"] = 0
            elif name == "speaker":
                self.speaker_status.set("Speaker active" if value else "Speaker disconnected · retrying")
            elif name == "reply_complete":
                self.replay_button.configure(state="normal")
            elif name == "spoken_voice":
                self.spoken_voice_id = value
                self.show_voice()
            elif name == "voices":
                self.voices_loaded(*value)
            elif name == "device":
                direction, label = value
                self.live_devices[direction] = label
                self.show_devices()
            elif name == "agent_checked":
                self.checking = False
                self.next_check = time.monotonic() + AGENT_CHECK
                if value and self.talk is not None:
                    self.agent_left(AGENT_ENDED, GONE)
                elif value and self.worker is None and self.status.get() != AGENT_ENDED:  # Which says more
                    self.status.set("The agent is no longer running, so its voice is off.")
            elif name == "memory":
                self.memory_note.set(value)
            elif name == "meter":
                self.meter["value"] = value
            elif name in ("reply_start", "text"):
                self.reply.configure(state="normal")
                if name == "reply_start":
                    self.replay_button.configure(state="disabled")
                    self.reply.delete("1.0", "end")
                else:
                    self.reply.insert("end", value)
                    self.reply.see("end")
                self.reply.configure(state="disabled")
            elif name == "ended":
                self.worker = None
                self.live_devices = {}
                self.show_devices()
                self.start_button.configure(state="normal")
                self.stop_button.configure(state="disabled")
                self.cut_button.configure(state="disabled")
                self.replay_button.configure(state="normal" if self.agent_reply else "disabled")
                self.mic_button.configure(state="disabled")
                self.mic_status.set("Mic idle")
                self.speaker_status.set("Speaker idle")
                self.meter["value"] = 0
                self.show_talk()
                if self.stop.is_set():
                    self.status.set("Call ended")
                self.read_next()
        self.root.after(30, self.poll)

    def close(self):
        if self.close_by is None:
            self.close_by = time.monotonic() + CLOSE_TIMEOUT
        self.stop.set()
        if self.talk is not None:
            self.talk.cancel()
        self.stop_reading()
        if self.worker is not None:
            self.status.set("Stopping…")
            self.root.after(50, self.close)
        elif time.monotonic() < self.close_by and (
                self.reading is not None or self.talk is not None and not self.talk.microphone_off.is_set()):
            self.root.after(50, self.close)
        else:
            self.root.destroy()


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


def main():
    if not agent_voice.open_app(keep_agent=agent_voice.KEEP_AGENT in sys.argv):
        agent_voice.show_window()
        return
    try:
        open_window()
    finally:
        agent_voice.close_app()


def open_window():
    root = tk.Tk()
    logging_available = configure_logging()
    if logging_available:
        LOG.info("Workspace Voice opened")
    install_hooks()

    def callback_failed(kind, error, trace):
        log_exception("Window action", error)

    root.report_callback_exception = callback_failed
    try:
        import sounddevice as sd
        import websockets.asyncio.client
    except ImportError:
        LOG.warning("Required app dependencies are unavailable")
        messagebox.showerror("Workspace Voice", "Install requirements.txt with the Python interpreter you use to launch the app.")
        root.destroy()
        return
    try:
        devices = sd.query_devices()
        defaults = {direction: device_label(sd, None, None, direction) for direction in ("input", "output")}
        app = App(root, devices, sd.query_hostapis(), defaults)
        if not logging_available:
            app.settings_status.set("Could not write the local diagnostic log.")
        app.watch_agent()
    except sd.PortAudioError:
        LOG.warning("Windows audio device enumeration failed")
        messagebox.showerror("Workspace Voice", "Windows audio devices could not be listed.")
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
