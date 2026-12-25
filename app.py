"""Native Windows UI for Workspace Voice."""

import asyncio
import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from uuid import uuid4

from diagnostics import (LOG, LOG_PATH, configure_logging, failure_details,
                         install_hooks, log_exception)
from settings import APP_DATA, load_settings, save_settings
from voice import ConversationDisconnected, VoiceSession, session_error


MEMORY = APP_DATA / "memory.txt"


class App:
    def __init__(self, root, devices, host_apis):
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
        self.tutor = tk.BooleanVar()
        self.include_memory = tk.BooleanVar()
        self.spoken_voice = tk.StringVar(value="No audio played yet")
        self.mic_status = tk.StringVar(value="Mic idle")
        self.speaker_status = tk.StringVar(value="Speaker idle")
        root.title("Workspace Voice")
        root.minsize(570, 470)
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
        ttk.Checkbutton(panel, text="Allow Tutor checkpoint lookup for this call", variable=self.tutor).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(9, 0))
        ttk.Checkbutton(panel, text="Include saved memory in this call", variable=self.include_memory).grid(
            row=6, column=0, columnspan=3, sticky="w")

        ttk.Label(panel, text="Reply").grid(row=7, column=0, sticky="w", pady=(9, 0))
        ttk.Label(panel, textvariable=self.spoken_voice).grid(row=7, column=1, columnspan=2, sticky="e")
        self.reply = tk.Text(panel, height=5, wrap="word", state="disabled")
        self.reply.grid(row=8, column=0, columnspan=3, sticky="nsew")
        ttk.Label(panel, text="Saved memory · editable and stored on this PC").grid(
            row=9, column=0, columnspan=3, sticky="w", pady=(9, 0))
        self.memory = tk.Text(panel, height=4, wrap="word")
        self.memory.grid(row=10, column=0, columnspan=3, sticky="ew")
        try:
            if MEMORY.is_file():
                self.memory.insert("1.0", MEMORY.read_text(encoding="utf-8")[:2000])
        except (OSError, UnicodeError):
            self.status.set("Saved memory could not be read.")
        ttk.Button(panel, text="Save memory", command=self.save_memory).grid(row=11, column=2, sticky="e", pady=5)

        controls = ttk.Frame(panel)
        controls.grid(row=12, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.start_button = ttk.Button(controls, text="Start", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="Stop", command=self.stop_call, state="disabled")
        self.stop_button.pack(side="left", padx=5)
        self.cut_button = ttk.Button(controls, text="Interrupt", command=self.interrupt, state="disabled")
        self.cut_button.pack(side="left")
        self.replay_button = ttk.Button(controls, text="Replay reply", command=self.replay, state="disabled")
        self.replay_button.pack(side="left", padx=5)
        self.meter = ttk.Progressbar(controls, maximum=1, length=110)
        self.meter.pack(side="right")
        ttk.Label(controls, textvariable=self.mic_status).pack(side="right", padx=5)
        ttk.Label(panel, textvariable=self.status, wraplength=520).grid(row=13, column=0, columnspan=3, sticky="w", pady=(7, 0))
        self.mic_button = ttk.Button(panel, text="Reconnect microphone", command=self.choose_microphone, state="disabled")
        self.mic_button.grid(row=14, column=0, columnspan=3, sticky="w")
        ttk.Label(panel, textvariable=self.speaker_status).grid(row=14, column=2, sticky="e")
        root.after(30, self.poll)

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
        self.saved = updated
        with self.voice_lock:
            self.voice_id = candidate
        self.settings_status.set("Settings saved. Voice applies to the next reply. Keys and devices apply to the next call.")
        if self.worker is None:
            self.status.set("Settings saved")

    def current_voice(self):
        with self.voice_lock:
            return self.voice_id

    def save_memory(self):
        text = self.memory.get("1.0", "end-1c")
        if len(text) > 2000:
            self.status.set("Keep saved memory under 2,000 characters.")
            return
        try:
            MEMORY.parent.mkdir(parents=True, exist_ok=True)
            pending = MEMORY.with_name(f"{uuid4().hex}.tmp")
            pending.write_text(text, encoding="utf-8")
            pending.replace(MEMORY)
        except OSError:
            self.status.set("Could not save your memory file.")
            return
        self.status.set("Memory saved. Enable it when you start a call to include it.")

    def start(self):
        if self.worker is not None:
            return
        if not self.saved["openai_key"] or not self.saved["eleven_key"]:
            self.settings_status.set("Enter both API keys and click Save settings.")
            self.tabs.select(self.settings_tab)
            return
        try:
            memory = MEMORY.read_text(encoding="utf-8")[:2000] if self.include_memory.get() and MEMORY.is_file() else ""
        except (OSError, UnicodeError):
            self.status.set("Could not load saved memory. Uncheck memory or save it again.")
            return
        config = dict(
            openai_key=os.getenv("OPENAI_API_KEY", self.saved["openai_key"]), 
            eleven_key=os.getenv("ELEVEN_LABS_API_KEY", self.saved["eleven_key"]),
            model=os.getenv("WORKSPACE_VOICE_OPENAI_MODEL", "gpt-realtime-2.1"),
            input=next((index for index, identity in self.inputs.values() if identity == self.saved.get("input")), None),
            output=next((index for index, identity in self.outputs.values() if identity == self.saved.get("output")), None),
            input_identity=self.saved.get("input"), output_identity=self.saved.get("output"),
            memory=memory, tutor=self.tutor.get(),
        )
        self.spoken_voice.set("No audio played yet")
        self.stop.clear()
        self.commands = queue.SimpleQueue()
        self.replay_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.cut_button.configure(state="normal")
        self.worker = threading.Thread(target=self.run, args=(config,), daemon=True)
        self.worker.start()

    def open_log(self):
        try:
            os.startfile(LOG_PATH)
        except OSError:
            messagebox.showwarning("Workspace Voice", "The local diagnostic log is unavailable.")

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

    def replay(self):
        if self.worker is not None:
            self.commands.put(("replay", None))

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
                self.mic_button.configure(state="normal")
                if not value:
                    self.meter["value"] = 0
            elif name == "speaker":
                self.speaker_status.set("Speaker active" if value else "Speaker disconnected · retrying")
            elif name == "reply_complete":
                self.replay_button.configure(state="normal")
            elif name == "spoken_voice":
                self.spoken_voice.set(f"Last audio voice ID: {value}")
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
                self.start_button.configure(state="normal")
                self.stop_button.configure(state="disabled")
                self.cut_button.configure(state="disabled")
                self.replay_button.configure(state="disabled")
                self.mic_button.configure(state="disabled")
                self.mic_status.set("Mic idle")
                self.speaker_status.set("Speaker idle")
                self.meter["value"] = 0
                if self.stop.is_set():
                    self.status.set("Call ended")
        self.root.after(30, self.poll)

    def close(self):
        self.stop.set()
        if self.worker is not None:
            self.status.set("Stopping…")
            self.root.after(50, self.close)
        else:
            self.root.destroy()


def should_reconnect(error):
    from websockets.exceptions import ConnectionClosedError

    if isinstance(error, ConnectionClosedError):
        return error.rcvd is None or error.rcvd.code in {1001, 1011, 1012, 1013, 1014}
    return isinstance(error, OSError) and not isinstance(error, PermissionError)


def main():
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
        app = App(root, devices, sd.query_hostapis())
        if not logging_available:
            app.settings_status.set("Could not write the local diagnostic log.")
    except sd.PortAudioError:
        LOG.warning("Windows audio device enumeration failed")
        messagebox.showerror("Workspace Voice", "Windows audio devices could not be listed.")
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
