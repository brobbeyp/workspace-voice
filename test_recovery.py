"""Offline recovery checks. Run with python -B -m unittest test_recovery."""

import asyncio
import json
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import App
from voice import ConversationDisconnected, VoiceSession, resolve_device


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = queue.SimpleQueue()
        self.commands = queue.SimpleQueue()
        self.stop = threading.Event()
        self.session = VoiceSession(
            {"input": None}, self.events, self.stop, self.commands, lambda: "test",
        )

    async def test_failed_speech_leaves_completed_text_available_to_replay(self):
        self.session.response_id = "reply"
        self.session.reply_parts = ["Complete ", "reply."]
        self.session.text = asyncio.Queue()
        self.session.playback.cut()
        await self.session.finish_response({"id": "reply", "status": "completed"}, AsyncMock())
        self.assertEqual(self.events.get_nowait(), ("reply_complete", None))

        async def speak(text, voice, generation, user_stopped):
            self.assertEqual(await text.get(), "Complete reply.")
            self.assertIsNone(await text.get())
            self.stop.set()

        self.session.speak = AsyncMock(side_effect=speak)
        self.commands.put(("replay", None))
        await asyncio.wait_for(self.session.controls(AsyncMock(), fake_audio(), None), 1)
        self.session.speak.assert_awaited_once()

    async def test_open_input_failure_allows_new_microphone_on_same_connection(self):
        send = AsyncMock()
        self.commands.put(("microphone", 4))
        task = asyncio.create_task(self.session.controls(send, fake_audio(fail_default=True), None))
        try:
            await asyncio.sleep(0.05)
            self.assertEqual(self.events.get_nowait(), ("microphone", False))
            self.assertEqual(self.events.get_nowait(), ("microphone", None))
            self.assertEqual(self.session.config["input"], 4)
            send.assert_awaited_once_with("input_audio_buffer.clear")
        finally:
            self.stop.set()
            await task

    async def test_stopped_input_reopens_automatically(self):
        adapter = fake_audio()
        first = adapter.RawInputStream(None)
        first.active = False
        recovered = adapter.RawInputStream(None)
        with patch.object(adapter, "RawInputStream", side_effect=[first, recovered]) as open_stream:
            with patch("voice.MIC_RETRY_SECONDS", 0):
                task = asyncio.create_task(self.session.controls(AsyncMock(), adapter, None))
                try:
                    await asyncio.sleep(0.05)
                    self.assertEqual([self.events.get_nowait() for _ in range(3)], [
                        ("microphone", None), ("microphone", False), ("microphone", None),
                    ])
                    self.assertEqual(open_stream.call_count, 2)
                    self.session.capture(b"\x00\x00")
                    self.assertEqual(self.events.get_nowait(), ("microphone", True))
                finally:
                    self.stop.set()
                    await task

    async def test_closed_conversation_is_classified_as_disconnected(self):
        async def socket():
            yield json.dumps({"type": "ignored"})

        with self.assertRaises(ConversationDisconnected):
            await self.session.receive(socket(), AsyncMock())

    async def test_false_interruption_resumes_exact_buffer(self):
        self.session.playback.buffer.extend(b"abcd")
        self.session.playback.set_paused(True)
        self.session.pending_turns["noise"] = (True, None)
        self.assertEqual(self.session.playback.read(4), bytes(4))
        send = AsyncMock()
        await self.session.resolve_turn("noise", "[cough]", send)
        send.assert_awaited_once_with("conversation.item.delete", item_id="noise")
        self.assertEqual(self.session.playback.read(4), b"abcd")

    async def test_short_correction_discards_audio_and_requests_new_reply(self):
        self.session.response_id = "old"
        self.session.playback.buffer.extend(b"abcd")
        self.session.playback.set_paused(True)
        self.session.pending_turns["correction"] = (True, None)
        send = AsyncMock()
        await self.session.resolve_turn("correction", "Wait.", send)
        self.assertEqual(self.session.playback.read(4), bytes(4))
        self.assertEqual([call.args[0] for call in send.await_args_list], [
            "response.cancel", "response.create",
        ])
        self.assertIn("Do not assume", send.await_args.kwargs["response"]["instructions"])

    async def test_transcription_timeout_falls_back_to_audio(self):
        self.session.pending_turns["speech"] = (False, None)
        send = AsyncMock()
        await self.session.resolve_turn("speech", None, send)
        send.assert_awaited_once_with("response.create")

    async def test_missing_speech_stop_releases_paused_playback(self):
        self.session.speech_item = "unfinished"
        self.session.listening = True
        self.session.pending_turns["unfinished"] = (True, 0)
        self.session.playback.buffer.extend(b"abcd")
        self.session.playback.set_paused(True)
        send = AsyncMock()
        task = asyncio.create_task(self.session.controls(send, fake_audio(), None))
        try:
            async with asyncio.timeout(1):
                while self.session.playback.paused:
                    await asyncio.sleep(0.01)
            self.assertFalse(self.session.listening)
            self.assertEqual(self.session.playback.read(4), b"abcd")
            send.assert_awaited_once_with("input_audio_buffer.clear")
        finally:
            self.stop.set()
            await task

    async def test_speaker_reopens_and_waits_for_render_callback(self):
        stopped = SimpleNamespace(start=lambda: None, close=lambda: None, active=False)
        self.session.config["output"] = None

        def reopen(**options):
            return SimpleNamespace(
                start=lambda: options["callback"](bytearray(2), 1, None, None),
                close=lambda: None,
                active=True,
            )

        adapter = fake_audio()
        initial_streams = iter([stopped])

        def output(**options):
            return next(initial_streams, None) or reopen(**options)

        adapter.RawOutputStream = output
        with patch("voice.MIC_RETRY_SECONDS", 0):
            task = asyncio.create_task(self.session.monitor_output(adapter, lambda *args: None))
            try:
                async with asyncio.timeout(1):
                    while self.events.qsize() < 2:
                        await asyncio.sleep(0.01)
                self.assertEqual(self.events.get_nowait(), ("speaker", False))
                self.assertEqual(self.events.get_nowait(), ("speaker", True))
            finally:
                self.stop.set()
                await task

    async def test_call_starts_receives_turn_and_releases_devices_on_stop(self):
        opened = []
        closed = []
        sent = []
        self.session.config.update(output=None, model="test", openai_key="fake", memory="", tutor=False)

        def stream(name, callback, **options):
            opened.append(name)

            def start():
                if name == "input":
                    callback(b"\0\0", 1, None, None)
                else:
                    callback(bytearray(2), 1, None, None)

            return SimpleNamespace(start=start, close=lambda: closed.append(name), active=True)

        async def provider_events():
            yield json.dumps({"type": "input_audio_buffer.speech_started", "item_id": "turn"})
            yield json.dumps({"type": "input_audio_buffer.speech_stopped", "item_id": "turn"})
            yield json.dumps({"type": "conversation.item.input_audio_transcription.completed",
                              "item_id": "turn", "transcript": "Hello"})
            await asyncio.Future()

        class Connection:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            def __aiter__(self):
                return provider_events()

            async def recv(self):
                return '{"type":"session.updated"}'

            async def send(self, payload):
                sent.append(json.loads(payload)["type"])

        with (
            patch("sounddevice.RawInputStream", side_effect=lambda **options: stream("input", **options)),
            patch("sounddevice.RawOutputStream", side_effect=lambda **options: stream("output", **options)),
            patch("websockets.asyncio.client.connect", return_value=Connection()),
        ):
            task = asyncio.create_task(self.session.run())
            try:
                async with asyncio.timeout(1):
                    while "input_audio_buffer.append" not in sent or len(opened) < 2:
                        await asyncio.sleep(0.01)
                self.assertIn("session.update", sent)
                self.assertIn("response.create", sent)
            finally:
                self.stop.set()
                await asyncio.wait_for(task, 1)
        self.assertCountEqual(closed, ["input", "output"])


def fake_audio(fail_default=False):
    class PortAudioError(Exception):
        pass

    def open_stream(device, **options):
        if device is None and fail_default:
            raise PortAudioError()
        return SimpleNamespace(start=lambda: None, close=lambda: None, active=True)

    return SimpleNamespace(RawInputStream=open_stream, PortAudioError=PortAudioError)


class ReconnectTests(unittest.TestCase):
    def test_selected_microphone_can_return_at_a_different_index(self):
        adapter = SimpleNamespace(
            query_hostapis=lambda: [{"name": "WASAPI"}],
            query_devices=lambda: [
                {"name": "Other", "hostapi": 0, "max_input_channels": 1},
                {"name": "USB mic", "hostapi": 0, "max_input_channels": 1},
            ],
        )
        self.assertEqual(resolve_device(adapter, 0, ["USB mic", "WASAPI"], "input"), 1)

    def test_transient_disconnect_retries_once_and_preserves_completed_reply(self):
        app = SimpleNamespace(
            stop=threading.Event(), events=queue.SimpleQueue(),
            commands=queue.SimpleQueue(), current_voice=lambda: "test",
        )
        attempts = []

        class Session:
            def __init__(self, config, *args):
                attempts.append(dict(config))
                self.completed_reply = "Keep this reply."

            async def run(self):
                raise ConversationDisconnected()

        with patch("app.VoiceSession", Session):
            App.run(app, {})

        self.assertEqual(attempts, [
            {}, {"completed_reply": "Keep this reply.", "reconnected": True},
        ])
        self.assertEqual(app.events.get_nowait(), ("reconnecting", None))
        self.assertEqual(app.events.get_nowait()[0], "status")
        self.assertEqual(app.events.get_nowait(), ("ended", None))
