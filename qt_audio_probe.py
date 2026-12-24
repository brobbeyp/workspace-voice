"""Local Qt Multimedia headset test. No recording or network access."""

from array import array
from math import pi, sin

from PySide6.QtCore import QBuffer, QIODevice, QSignalBlocker, QTimer
from PySide6.QtMultimedia import QAudio, QAudioFormat, QAudioSink, QAudioSource, QMediaDevices
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)


class AudioProbe(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Qt headset tester")
        self.resize(515, 270)
        self.media = QMediaDevices(self)
        self.source = self.capture = self.sink = self.buffer = None
        self.input_id = self.output_id = None
        self.mic = QComboBox()
        self.speaker = QComboBox()
        self.mic_status = QLabel("Mic idle")
        self.speaker_status = QLabel("Speaker idle")
        self.level = QProgressBar()
        self.level.setRange(0, 100)
        self.start = QPushButton("Start local test")
        self.start.setCheckable(True)
        self.tone = QCheckBox("Play repeating quiet test tone")
        layout = QVBoxLayout(self)
        for widget in (QLabel("Microphone"), self.mic, self.mic_status, self.level,
                       QLabel("Speaker"), self.speaker, self.speaker_status, self.tone, self.start):
            layout.addWidget(widget)
        self.media.audioInputsChanged.connect(self.refresh)
        self.media.audioOutputsChanged.connect(self.refresh)
        self.mic.currentIndexChanged.connect(self.refresh)
        self.speaker.currentIndexChanged.connect(self.refresh)
        self.start.toggled.connect(self.refresh)
        self.tone.toggled.connect(self.refresh)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.refresh()

    def select(self, picker, devices, default):
        selected = picker.currentData() or b""
        label = picker.currentText()
        with QSignalBlocker(picker):
            picker.clear()
            picker.addItem(f"Windows default · {default.description() or 'unavailable'}", b"")
            for device in devices:
                picker.addItem(device.description(), bytes(device.id()))
            index = next((i for i in range(picker.count()) if picker.itemData(i) == selected), -1)
            if index < 0:
                picker.addItem(label.removesuffix(" (disconnected)") + " (disconnected)", selected)
                index = picker.count() - 1
            picker.setCurrentIndex(index)
        if not selected:
            return None if default.isNull() else default
        return next((device for device in devices if bytes(device.id()) == selected), None)

    def stop_input(self):
        if self.source is not None:
            self.source.stop()
            self.source.deleteLater()
        self.source = self.capture = self.input_id = None
        self.level.setValue(0)

    def stop_output(self):
        if self.sink is not None:
            self.sink.stop()
            self.sink.deleteLater()
        if self.buffer is not None:
            self.buffer.close()
            self.buffer.deleteLater()
        self.sink = self.buffer = self.output_id = None

    def refresh(self, *_):
        mic = self.select(self.mic, self.media.audioInputs(), self.media.defaultAudioInput())
        speaker = self.select(self.speaker, self.media.audioOutputs(), self.media.defaultAudioOutput())
        if not self.start.isChecked():
            self.stop_input()
            self.stop_output()
            self.mic_status.setText("Mic idle")
            self.speaker_status.setText("Speaker idle")
            return
        self.update_input(mic)
        self.update_output(speaker)

    def update_input(self, device):
        if device is None:
            self.stop_input()
            self.mic_status.setText("Selected microphone disconnected")
            return
        key = bytes(device.id())
        if key == self.input_id and self.capture is not None and self.source.state() != QAudio.State.StoppedState:
            return
        self.stop_input()
        self.input_id = key
        self.source = QAudioSource(device, device.preferredFormat(), self)
        self.capture = self.source.start()
        self.mic_status.setText(f"Waiting for frames · {device.description()}")
        if self.capture is not None:
            self.capture.readyRead.connect(lambda: self.read_meter(device))

    def read_meter(self, device):
        if self.capture is None or self.input_id != bytes(device.id()):
            return
        data = bytes(self.capture.readAll())
        if not data:
            return
        sample_format = self.source.format().sampleFormat()
        kind, scale = {
            QAudioFormat.SampleFormat.Int16: ("h", 32768),
            QAudioFormat.SampleFormat.Int32: ("i", 2147483648),
            QAudioFormat.SampleFormat.Float: ("f", 1),
            QAudioFormat.SampleFormat.UInt8: ("B", 128),
        }.get(sample_format, ("B", 128))
        samples = array(kind)
        samples.frombytes(data[:len(data) // samples.itemsize * samples.itemsize])
        center = 128 if kind == "B" else 0
        peak = max((abs(value - center) for value in samples), default=0)
        self.level.setValue(min(100, int(100 * peak / scale)))
        self.mic_status.setText(f"Receiving audio · {device.description()}")

    def update_output(self, device):
        if device is None or not self.tone.isChecked():
            self.stop_output()
            self.speaker_status.setText(
                "Selected speaker disconnected" if device is None else f"Selected · {device.description()}"
            )
            return
        key = bytes(device.id())
        if key != self.output_id or self.sink is None or self.sink.state() == QAudio.State.StoppedState:
            self.stop_output()
            self.output_id = key
            fmt = QAudioFormat(device.preferredFormat())
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            if not device.isFormatSupported(fmt):
                self.speaker_status.setText("Speaker does not support the test tone format")
                return
            samples = array("h")
            rate = fmt.sampleRate()
            for index in range(rate // 4):
                value = int(1000 * sin(2 * pi * 440 * index / rate))
                samples.extend([value] * fmt.channelCount())
            self.buffer = QBuffer(self)
            self.buffer.setData(samples.tobytes())
            self.buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            self.sink = QAudioSink(device, fmt, self)
            self.sink.start(self.buffer)
        elif self.sink.state() == QAudio.State.IdleState:
            self.sink.stop()
            self.buffer.seek(0)
            self.sink.start(self.buffer)
        self.speaker_status.setText(f"Test tone · {device.description()}")

    def closeEvent(self, event):
        self.timer.stop()
        self.stop_input()
        self.stop_output()
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication([])
    probe = AudioProbe()
    probe.show()
    app.exec()
