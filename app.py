from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import imageio_ffmpeg
import numpy as np
import sounddevice as sd
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QListWidget,
    QListWidgetItem,
    QSlider,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "VoiceBridge"
SAMPLE_RATE = 48_000
BLOCK_SIZE = 960  # 20 ms at 48 kHz
SUPPORTED_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma", ".aiff", ".aif"}


class MicRingBuffer:
    """Small lock-protected mono ring buffer shared by the audio callbacks."""

    def __init__(self, capacity: int = SAMPLE_RATE * 4) -> None:
        self.buffer = np.zeros(capacity, dtype=np.float32)
        self.capacity = capacity
        self.read_pos = 0
        self.write_pos = 0
        self.count = 0
        self.lock = threading.Lock()

    def write(self, values: np.ndarray) -> None:
        data = np.asarray(values, dtype=np.float32).reshape(-1)
        if data.size == 0:
            return
        if data.size >= self.capacity:
            data = data[-self.capacity :]
        with self.lock:
            overflow = max(0, self.count + data.size - self.capacity)
            if overflow:
                self.read_pos = (self.read_pos + overflow) % self.capacity
                self.count -= overflow
            first = min(data.size, self.capacity - self.write_pos)
            self.buffer[self.write_pos : self.write_pos + first] = data[:first]
            rest = data.size - first
            if rest:
                self.buffer[:rest] = data[first:]
            self.write_pos = (self.write_pos + data.size) % self.capacity
            self.count += data.size

    def read(self, frames: int) -> np.ndarray:
        out = np.zeros(frames, dtype=np.float32)
        with self.lock:
            # Keep pass-through latency bounded if the input and output device clocks drift.
            target = frames * 3
            if self.count > target:
                discard = self.count - target
                self.read_pos = (self.read_pos + discard) % self.capacity
                self.count -= discard
            take = min(frames, self.count)
            if take:
                first = min(take, self.capacity - self.read_pos)
                out[:first] = self.buffer[self.read_pos : self.read_pos + first]
                rest = take - first
                if rest:
                    out[first:take] = self.buffer[:rest]
                self.read_pos = (self.read_pos + take) % self.capacity
                self.count -= take
        return out

    def available(self) -> int:
        with self.lock:
            return self.count

    def read_resampled(
        self, frames: int, ratio: float, phase: float
    ) -> tuple[np.ndarray, float]:
        """Read audio with gentle adaptive resampling.

        The input and output devices have independent hardware clocks. A tiny,
        occupancy-controlled ratio correction prevents the ring buffer from
        slowly drifting toward overflow or underrun.
        """
        ratio = float(np.clip(ratio, 0.995, 1.005))
        positions = phase + np.arange(frames, dtype=np.float32) * ratio
        last_position = float(positions[-1]) if frames else phase
        required = int(np.floor(last_position)) + 2
        consume = int(np.floor(phase + frames * ratio))
        next_phase = phase + frames * ratio - consume

        out = np.zeros(frames, dtype=np.float32)
        with self.lock:
            if self.count < required:
                # Drop an incomplete stale block rather than replaying delayed
                # speech on a later callback.
                self.read_pos = self.write_pos
                self.count = 0
                return out, 0.0

            first = min(required, self.capacity - self.read_pos)
            source = np.empty(required, dtype=np.float32)
            source[:first] = self.buffer[self.read_pos:self.read_pos + first]
            rest = required - first
            if rest:
                source[first:] = self.buffer[:rest]

            left = positions.astype(np.int32)
            fraction = positions - left
            out[:] = source[left] + (source[left + 1] - source[left]) * fraction

            self.read_pos = (self.read_pos + consume) % self.capacity
            self.count -= consume

        return out, next_phase


@dataclass
class DeviceChoice:
    index: int
    name: str
    host_api: str
    max_channels: int

    @property
    def label(self) -> str:
        return f"{self.name}  ·  {self.host_api}"


class AudioEngine:
    """Routes either the loaded recording or the live microphone to a virtual output."""

    def __init__(self) -> None:
        self.mic_buffer = MicRingBuffer()
        self.audio: Optional[np.ndarray] = None
        self.position = 0
        self.state = "stopped"  # playing, paused, stopped
        self.volume = 1.0
        self.mix_mic = False
        self.output_channels = 2
        self.input_stream: Optional[sd.InputStream] = None
        self.output_stream: Optional[sd.OutputStream] = None
        self.lock = threading.RLock()
        self.last_callback_error: Optional[str] = None
        self._resample_phase = 0.0
        self._target_buffer_frames = BLOCK_SIZE * 4

    @property
    def connected(self) -> bool:
        return self.input_stream is not None and self.output_stream is not None

    def start(self, input_device: int, output_device: int) -> None:
        self.disconnect()
        self.mic_buffer = MicRingBuffer()
        self._resample_phase = 0.0
        output_info = sd.query_devices(output_device)
        self.output_channels = 2 if int(output_info.get("max_output_channels", 0)) >= 2 else 1

        try:
            self.input_stream = sd.InputStream(
                device=input_device,
                channels=1,
                samplerate=SAMPLE_RATE,
                blocksize=BLOCK_SIZE,
                dtype="float32",
                latency="high",
                callback=self._input_callback,
            )
            self.output_stream = sd.OutputStream(
                device=output_device,
                channels=self.output_channels,
                samplerate=SAMPLE_RATE,
                blocksize=BLOCK_SIZE,
                dtype="float32",
                latency="high",
                callback=self._output_callback,
            )
            # Start capture first and prefill the ring buffer. Starting both
            # streams simultaneously makes the first output callbacks prone
            # to underruns before the input callback has delivered any audio.
            self.input_stream.start()
            deadline = time.monotonic() + 1.0
            while (
                self.mic_buffer.available() < self._target_buffer_frames
                and time.monotonic() < deadline
            ):
                time.sleep(0.002)
            if self.mic_buffer.available() < self._target_buffer_frames:
                raise RuntimeError(
                    "The microphone did not provide enough audio to initialize "
                    "the low-dropout buffer."
                )
            self.output_stream.start()
        except Exception:
            self.disconnect()
            raise

    def disconnect(self) -> None:
        for stream_name in ("output_stream", "input_stream"):
            stream = getattr(self, stream_name)
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
                setattr(self, stream_name, None)

    def load(self, audio: np.ndarray) -> None:
        with self.lock:
            self.audio = np.asarray(audio, dtype=np.float32).reshape(-1)
            self.position = 0
            self.state = "stopped"

    def play(self) -> None:
        with self.lock:
            if self.audio is None or self.audio.size == 0:
                raise RuntimeError("Load an audio file before pressing Play.")
            if self.position >= self.audio.size:
                self.position = 0
            self.state = "playing"

    def pause(self) -> None:
        with self.lock:
            self.state = "paused"

    def stop(self) -> None:
        with self.lock:
            self.state = "stopped"
            self.position = 0

    def seek(self, fraction: float) -> None:
        with self.lock:
            if self.audio is not None:
                self.position = int(np.clip(fraction, 0.0, 1.0) * self.audio.size)

    def set_volume(self, value: float) -> None:
        with self.lock:
            self.volume = float(np.clip(value, 0.0, 1.0))

    def set_mix_mic(self, enabled: bool) -> None:
        with self.lock:
            self.mix_mic = bool(enabled)

    def snapshot(self) -> tuple[str, int, int, bool]:
        with self.lock:
            total = int(self.audio.size) if self.audio is not None else 0
            return self.state, int(self.position), total, self.connected

    def _input_callback(self, indata, frames, time_info, status) -> None:
        if status:
            self.last_callback_error = str(status)
        # Input is opened as mono. Copy because PortAudio owns the callback buffer.
        self.mic_buffer.write(indata[:, 0].copy())

    def _output_callback(self, outdata, frames, time_info, status) -> None:
        if status:
            self.last_callback_error = str(status)
        buffered = self.mic_buffer.available()
        target = self._target_buffer_frames
        # If the ring is filling up, consume very slightly faster; if it is
        # draining, consume slightly slower. This tracks real device-clock drift.
        correction = (buffered - target) / max(target * 200.0, 1.0)
        ratio = float(np.clip(1.0 + correction, 0.995, 1.005))
        live_mic, self._resample_phase = self.mic_buffer.read_resampled(
            frames, ratio, self._resample_phase
        )
        with self.lock:
            is_playing = self.state == "playing" and self.audio is not None
            volume = self.volume
            mix_mic = self.mix_mic
            if is_playing:
                start = self.position
                end = min(start + frames, self.audio.size)
                playback = np.zeros(frames, dtype=np.float32)
                count = end - start
                if count > 0:
                    playback[:count] = self.audio[start:end]
                self.position = end
                if end >= self.audio.size:
                    self.state = "stopped"
                if mix_mic:
                    mono = np.clip(playback * volume + live_mic, -1.0, 1.0)
                else:
                    mono = playback * volume
            else:
                mono = live_mic

        if self.output_channels == 1:
            outdata[:, 0] = mono
        else:
            outdata[:, 0] = mono
            outdata[:, 1] = mono


class DecodeWorker(QThread):
    loaded = Signal(object, str)
    failed = Signal(str)

    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path

    def run(self) -> None:
        try:
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            command = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                self.path,
                "-vn",
                "-f",
                "f32le",
                "-acodec",
                "pcm_f32le",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "pipe:1",
            ]
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            if result.returncode != 0:
                message = result.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(message or "The audio decoder could not read this file.")
            audio = np.frombuffer(result.stdout, dtype="<f4").copy()
            if audio.size == 0:
                raise RuntimeError("No audio stream was found in that file.")
            # Guard against corrupted/non-finite samples without changing normal audio.
            audio = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
            self.loaded.emit(audio, self.path)
        except Exception as exc:
            self.failed.emit(str(exc))


def get_audio_devices() -> tuple[list[DeviceChoice], list[DeviceChoice]]:
    devices = sd.query_devices()
    host_apis = sd.query_hostapis()
    inputs: list[DeviceChoice] = []
    outputs: list[DeviceChoice] = []
    for index, info in enumerate(devices):
        host_index = int(info.get("hostapi", 0))
        host_name = host_apis[host_index]["name"] if host_index < len(host_apis) else "Audio"
        name = str(info.get("name", f"Device {index}"))
        if int(info.get("max_input_channels", 0)) >= 1:
            inputs.append(DeviceChoice(index, name, host_name, int(info["max_input_channels"])))
        if int(info.get("max_output_channels", 0)) >= 1:
            outputs.append(DeviceChoice(index, name, host_name, int(info["max_output_channels"])))
    return inputs, outputs


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


class VoiceBridgeWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} · Audio Relay")
        self.setMinimumSize(820, 700)
        self.resize(960, 780)
        self.setAcceptDrops(True)
        self.engine = AudioEngine()
        self.current_path: Optional[str] = None
        self.library_paths: list[str] = []
        self.decode_worker: Optional[DecodeWorker] = None
        self._seeking = False
        self._play_after_load = False
        self._build_ui()
        self.load_library_settings()
        self.refresh_devices()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_transport)
        self.timer.start(100)

    def _build_ui(self) -> None:
        # Put the whole page in a scroll area so smaller screens can still reach
        # every control. The sound list has its own independent scrollbar.
        scroll_area = QScrollArea()
        scroll_area.setObjectName("pageScroll")
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)

        root = QWidget()
        root.setObjectName("root")
        scroll_area.setWidget(root)
        self.setCentralWidget(scroll_area)
        page = QVBoxLayout(root)
        page.setContentsMargins(30, 26, 30, 24)
        page.setSpacing(18)

        header = QHBoxLayout()
        brand_col = QVBoxLayout()
        brand_col.setSpacing(3)
        eyebrow = QLabel("AUDIO ROUTING STUDIO")
        eyebrow.setObjectName("eyebrow")
        brand = QLabel("VoiceBridge")
        brand.setObjectName("brand")
        subtitle = QLabel("Send a recording to your meeting, then return to your live mic instantly.")
        subtitle.setObjectName("subtitle")
        brand_col.addWidget(eyebrow)
        brand_col.addWidget(brand)
        brand_col.addWidget(subtitle)
        header.addLayout(brand_col)
        header.addStretch(1)
        self.connection_badge = QLabel("●  DISCONNECTED")
        self.connection_badge.setObjectName("badgeOff")
        header.addWidget(self.connection_badge, 0, Qt.AlignmentFlag.AlignTop)
        page.addLayout(header)

        devices_card = self.make_card()
        devices_layout = QVBoxLayout(devices_card)
        devices_layout.setContentsMargins(20, 18, 20, 18)
        devices_layout.setSpacing(14)
        title_row = QHBoxLayout()
        title = QLabel("01  ·  AUDIO DEVICES")
        title.setObjectName("sectionTitle")
        title_row.addWidget(title)
        title_row.addStretch(1)
        self.refresh_button = QPushButton("↻  Refresh")
        self.refresh_button.setObjectName("ghostButton")
        self.refresh_button.clicked.connect(self.refresh_devices)
        title_row.addWidget(self.refresh_button)
        devices_layout.addLayout(title_row)

        device_grid = QHBoxLayout()
        device_grid.setSpacing(14)
        input_col = QVBoxLayout()
        input_col.setSpacing(7)
        input_label = QLabel("LIVE MICROPHONE  →  USE WHEN PAUSED")
        input_label.setObjectName("fieldLabel")
        self.input_combo = QComboBox()
        self.input_combo.setMinimumHeight(42)
        input_col.addWidget(input_label)
        input_col.addWidget(self.input_combo)
        output_col = QVBoxLayout()
        output_col.setSpacing(7)
        output_label = QLabel("VIRTUAL OUTPUT  →  SELECT CABLE INPUT")
        output_label.setObjectName("fieldLabel")
        self.output_combo = QComboBox()
        self.output_combo.setMinimumHeight(42)
        output_col.addWidget(output_label)
        output_col.addWidget(self.output_combo)
        device_grid.addLayout(input_col, 1)
        device_grid.addLayout(output_col, 1)
        devices_layout.addLayout(device_grid)

        self.connect_button = QPushButton("Connect audio devices")
        self.connect_button.setObjectName("primaryButton")
        self.connect_button.setMinimumHeight(44)
        self.connect_button.clicked.connect(self.toggle_connection)
        devices_layout.addWidget(self.connect_button)
        page.addWidget(devices_card)

        media_card = self.make_card()
        media_layout = QVBoxLayout(media_card)
        media_layout.setContentsMargins(20, 18, 20, 18)
        media_layout.setSpacing(15)
        media_title = QLabel("02  ·  RECORDING PLAYBACK")
        media_title.setObjectName("sectionTitle")
        media_layout.addWidget(media_title)

        file_row = QHBoxLayout()
        file_tile = QFrame()
        file_tile.setObjectName("fileTile")
        file_tile_layout = QHBoxLayout(file_tile)
        file_tile_layout.setContentsMargins(13, 11, 13, 11)
        file_tile_layout.setSpacing(10)
        file_icon = QLabel("♫")
        file_icon.setObjectName("musicIcon")
        file_tile_layout.addWidget(file_icon)
        file_text_col = QVBoxLayout()
        file_text_col.setSpacing(2)
        self.file_name = QLabel("No recording selected")
        self.file_name.setObjectName("fileName")
        self.file_hint = QLabel("Drop an audio file here or choose a file")
        self.file_hint.setObjectName("muted")
        file_text_col.addWidget(self.file_name)
        file_text_col.addWidget(self.file_hint)
        file_tile_layout.addLayout(file_text_col, 1)
        file_row.addWidget(file_tile, 1)
        self.open_button = QPushButton("Choose file")
        self.open_button.setObjectName("secondaryButton")
        self.open_button.setMinimumHeight(48)
        self.open_button.clicked.connect(self.choose_file)
        file_row.addWidget(self.open_button)
        media_layout.addLayout(file_row)

        library_header = QHBoxLayout()
        library_title = QLabel("SOUND LIBRARY")
        library_title.setObjectName("fieldLabel")
        library_header.addWidget(library_title)
        library_header.addStretch(1)
        self.add_files_button = QPushButton("+ Add recordings")
        self.add_files_button.setObjectName("ghostButton")
        self.add_files_button.clicked.connect(self.add_library_files)
        self.remove_file_button = QPushButton("Remove selected")
        self.remove_file_button.setObjectName("ghostButton")
        self.remove_file_button.clicked.connect(self.remove_library_files)
        library_header.addWidget(self.add_files_button)
        library_header.addWidget(self.remove_file_button)
        media_layout.addLayout(library_header)

        self.library_list = QListWidget()
        self.library_list.setObjectName("libraryList")
        self.library_list.setSelectionMode(
            self.library_list.SelectionMode.SingleSelection
        )
        # A larger viewport shows more recordings; extra items remain reachable
        # with the list's own vertical scrollbar.
        self.library_list.setMinimumHeight(250)
        self.library_list.setMaximumHeight(300)
        self.library_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.library_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.library_list.setUniformItemSizes(True)
        self.library_list.itemDoubleClicked.connect(self.play_library_item)
        media_layout.addWidget(self.library_list)

        seek_row = QHBoxLayout()
        self.elapsed_label = QLabel("00:00")
        self.elapsed_label.setObjectName("timeLabel")
        self.seek_slider = QSlider(Qt.Orientation.Horizontal)
        self.seek_slider.setRange(0, 1000)
        self.seek_slider.setEnabled(False)
        self.seek_slider.sliderPressed.connect(self.begin_seek)
        self.seek_slider.sliderReleased.connect(self.finish_seek)
        self.total_label = QLabel("00:00")
        self.total_label.setObjectName("timeLabel")
        seek_row.addWidget(self.elapsed_label)
        seek_row.addWidget(self.seek_slider, 1)
        seek_row.addWidget(self.total_label)
        media_layout.addLayout(seek_row)

        transport = QHBoxLayout()
        transport.setSpacing(10)
        self.play_button = QPushButton("▶   Play recording")
        self.play_button.setObjectName("playButton")
        self.play_button.setMinimumHeight(48)
        self.play_button.clicked.connect(self.play_pause)
        self.stop_button = QPushButton("■   Stop")
        self.stop_button.setObjectName("secondaryButton")
        self.stop_button.setMinimumHeight(48)
        self.stop_button.clicked.connect(self.stop_playback)
        transport.addWidget(self.play_button, 2)
        transport.addWidget(self.stop_button, 1)
        volume_col = QVBoxLayout()
        volume_col.setSpacing(4)
        volume_label_row = QHBoxLayout()
        volume_label = QLabel("PLAYBACK LEVEL")
        volume_label.setObjectName("fieldLabel")
        self.volume_value = QLabel("100%")
        self.volume_value.setObjectName("timeLabel")
        volume_label_row.addWidget(volume_label)
        volume_label_row.addStretch(1)
        volume_label_row.addWidget(self.volume_value)
        volume_col.addLayout(volume_label_row)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(100)
        self.volume_slider.valueChanged.connect(self.change_volume)
        volume_col.addWidget(self.volume_slider)
        transport.addLayout(volume_col, 1)
        media_layout.addLayout(transport)

        self.mix_checkbox = QCheckBox("Also pass my live microphone while the recording is playing")
        self.mix_checkbox.setObjectName("mixCheck")
        self.mix_checkbox.setChecked(False)
        self.mix_checkbox.toggled.connect(self.engine.set_mix_mic)
        media_layout.addWidget(self.mix_checkbox)
        page.addWidget(media_card)

        status_card = self.make_card()
        status_layout = QVBoxLayout(status_card)
        status_layout.setContentsMargins(20, 16, 20, 16)
        status_layout.setSpacing(10)
        status_title = QLabel("03  ·  WHAT MEET RECEIVES")
        status_title.setObjectName("sectionTitle")
        status_layout.addWidget(status_title)
        self.route_status = QLabel("Connect your devices to begin. Your live microphone will pass through while the recording is paused or stopped.")
        self.route_status.setObjectName("routeStatus")
        self.route_status.setWordWrap(True)
        self.route_status.setTextFormat(Qt.TextFormat.RichText)
        status_layout.addWidget(self.route_status)
        foot = QHBoxLayout()
        self.signal_label = QLabel("●  Waiting for connection")
        self.signal_label.setObjectName("muted")
        foot.addWidget(self.signal_label)
        foot.addStretch(1)
        rate_label = QLabel("48 kHz  ·  Adaptive clock sync  ·  Buffered audio")
        rate_label.setObjectName("muted")
        foot.addWidget(rate_label)
        status_layout.addLayout(foot)
        page.addWidget(status_card)

        help_row = QHBoxLayout()
        self.help_label = QLabel("MEET SETUP  ·  In Google Meet, choose “CABLE Output (VB-Audio Virtual Cable)” as your microphone.")
        self.help_label.setObjectName("helpText")
        self.help_label.setWordWrap(True)
        help_row.addWidget(self.help_label, 1)
        page.addLayout(help_row)
        page.addStretch(1)

        self.setStyleSheet(self.stylesheet())
        self.setFont(QFont("Segoe UI", 10))

    def make_card(self) -> QFrame:
        frame = QFrame()
        frame.setObjectName("card")
        return frame

    def stylesheet(self) -> str:
        return """
        QWidget#root { background: #0b1120; color: #e8eef8; }
        QLabel { color: #e8eef8; }
        QLabel#eyebrow { color: #6ea7ff; font-size: 10px; font-weight: 700; letter-spacing: 2px; }
        QLabel#brand { font-size: 30px; font-weight: 750; color: #f5f8ff; }
        QLabel#subtitle { color: #96a4ba; font-size: 12px; }
        QLabel#badgeOff { background: #2b1d28; color: #ff9aab; border: 1px solid #663344; border-radius: 12px; padding: 8px 11px; font-size: 10px; font-weight: 700; }
        QLabel#badgeOn { background: #132d2b; color: #70e0c3; border: 1px solid #245e54; border-radius: 12px; padding: 8px 11px; font-size: 10px; font-weight: 700; }
        QFrame#card { background: #131d30; border: 1px solid #26354d; border-radius: 16px; }
        QLabel#sectionTitle { color: #9db0ca; font-size: 11px; font-weight: 750; letter-spacing: 1.2px; }
        QLabel#fieldLabel { color: #7f91ac; font-size: 9px; font-weight: 750; letter-spacing: 1px; }
        QLabel#muted { color: #8292aa; font-size: 10px; }
        QLabel#timeLabel { color: #a7b5ca; font-size: 10px; font-family: Consolas; }
        QLabel#fileName { color: #f1f5fb; font-size: 12px; font-weight: 650; }
        QLabel#musicIcon { color: #78aaff; font-size: 27px; padding-left: 2px; }
        QLabel#routeStatus { color: #d7e3f5; font-size: 12px; }
        QLabel#helpText { color: #9db2ce; background: #12233b; border: 1px solid #24446a; border-radius: 12px; padding: 12px 14px; font-size: 11px; }
        QFrame#fileTile { background: #0e1728; border: 1px dashed #3c5374; border-radius: 11px; }
        QListWidget#libraryList { background: #0e1728; color: #e4ecf8; border: 1px solid #354763; border-radius: 9px; padding: 5px; font-size: 11px; }
        QListWidget#libraryList::item { padding: 9px 8px; min-height: 22px; border-radius: 6px; }
        QListWidget#libraryList::item:selected { background: #263f60; color: #ffffff; }
        QScrollArea#pageScroll { background: #0b1120; border: 0; }
        QScrollBar:vertical { background: #101a2b; width: 13px; margin: 2px; border-radius: 6px; }
        QScrollBar::handle:vertical { background: #526987; min-height: 28px; border-radius: 6px; }
        QScrollBar::handle:vertical:hover { background: #7898c0; }
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        QScrollBar:horizontal { background: #101a2b; height: 13px; margin: 2px; border-radius: 6px; }
        QScrollBar::handle:horizontal { background: #526987; min-width: 28px; border-radius: 6px; }
        QScrollBar::handle:horizontal:hover { background: #7898c0; }
        QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
        QComboBox { background: #0d1728; color: #e4ecf8; border: 1px solid #354763; border-radius: 9px; padding: 9px 10px; font-size: 11px; }
        QComboBox:hover { border-color: #5b86bd; }
        QComboBox QAbstractItemView { background: #17243a; color: #eef4ff; selection-background-color: #315a91; border: 1px solid #3b5272; }
        QPushButton { border: 0; border-radius: 10px; padding: 10px 14px; font-size: 11px; font-weight: 700; }
        QPushButton#primaryButton { color: #071426; background: #78adff; }
        QPushButton#primaryButton:hover { background: #95bdff; }
        QPushButton#primaryButton:disabled { background: #36445a; color: #8593a9; }
        QPushButton#secondaryButton { color: #d9e4f4; background: #263650; border: 1px solid #3b5272; }
        QPushButton#secondaryButton:hover { background: #304461; }
        QPushButton#ghostButton { color: #a9c8f4; background: transparent; padding: 6px 8px; }
        QPushButton#ghostButton:hover { background: #20304a; }
        QPushButton#playButton { color: #071426; background: #70dfc2; font-size: 12px; }
        QPushButton#playButton:hover { background: #91ecd4; }
        QSlider::groove:horizontal { height: 5px; background: #2c3b53; border-radius: 2px; }
        QSlider::sub-page:horizontal { background: #6ea7ff; border-radius: 2px; }
        QSlider::handle:horizontal { width: 13px; margin: -5px 0; border-radius: 6px; background: #eaf3ff; border: 2px solid #6ea7ff; }
        QCheckBox#mixCheck { color: #9eb0c8; font-size: 10px; spacing: 8px; }
        QCheckBox#mixCheck::indicator { width: 15px; height: 15px; border-radius: 4px; background: #0d1728; border: 1px solid #536985; }
        QCheckBox#mixCheck::indicator:checked { background: #70dfc2; border: 1px solid #70dfc2; }
        """

    def refresh_devices(self) -> None:
        old_input = self.input_combo.currentData()
        old_output = self.output_combo.currentData()
        self.input_combo.clear()
        self.output_combo.clear()
        try:
            inputs, outputs = get_audio_devices()
        except Exception as exc:
            self.signal_label.setText("●  Audio system unavailable")
            QMessageBox.warning(self, "Audio devices", f"Could not enumerate audio devices.\n\n{exc}")
            return
        for device in inputs:
            self.input_combo.addItem(device.label, device.index)
        for device in outputs:
            self.output_combo.addItem(device.label, device.index)
        if old_input is not None:
            match = self.input_combo.findData(old_input)
            if match >= 0:
                self.input_combo.setCurrentIndex(match)
        if old_output is not None:
            match = self.output_combo.findData(old_output)
            if match >= 0:
                self.output_combo.setCurrentIndex(match)
        else:
            for i in range(self.output_combo.count()):
                if "cable input" in str(self.output_combo.itemText(i)).lower():
                    self.output_combo.setCurrentIndex(i)
                    break
        self.signal_label.setText(f"●  {len(inputs)} microphone input(s) · {len(outputs)} output device(s) found")

    def toggle_connection(self) -> None:
        if self.engine.connected:
            self.engine.disconnect()
            self.update_connection_ui(False)
            return
        input_device = self.input_combo.currentData()
        output_device = self.output_combo.currentData()
        if input_device is None or output_device is None:
            QMessageBox.warning(self, "Select devices", "Choose a microphone input and an output device first.")
            return
        output_name = self.output_combo.currentText().lower()
        if "cable input" not in output_name:
            answer = QMessageBox.question(
                self,
                "Check virtual output",
                "The selected output does not appear to be VB-CABLE's “CABLE Input”.\n\n"
                "Meet will only receive this app if the output is routed to a virtual cable. Connect anyway?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            self.engine.start(int(input_device), int(output_device))
            self.update_connection_ui(True)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Could not connect audio",
                "The selected devices could not be opened at 48 kHz. Close other apps that may be using them, "
                "check Windows Sound settings, then try again.\n\nDetails:\n" + str(exc),
            )
            self.update_connection_ui(False)

    def update_connection_ui(self, connected: bool) -> None:
        if connected:
            self.connection_badge.setText("●  CONNECTED")
            self.connection_badge.setObjectName("badgeOn")
            self.connect_button.setText("Disconnect audio devices")
            self.route_status.setText("Live microphone is passing through to the virtual output. Press Play to send your recording instead.")
            self.signal_label.setText("●  Audio route active · 48 kHz")
        else:
            self.connection_badge.setText("●  DISCONNECTED")
            self.connection_badge.setObjectName("badgeOff")
            self.connect_button.setText("Connect audio devices")
            self.route_status.setText("Connect your devices to begin. Your live microphone will pass through while the recording is paused or stopped.")
            self.signal_label.setText("●  Waiting for connection")
        self.connection_badge.style().unpolish(self.connection_badge)
        self.connection_badge.style().polish(self.connection_badge)

    def load_library_settings(self) -> None:
        """Restore the user's sound library from Qt's per-user settings."""
        from PySide6.QtCore import QSettings

        settings = QSettings("VoiceBridge", "VoiceBridge")
        saved_paths = settings.value("sound_library", [], type=list)
        self.library_paths = [
            str(Path(path))
            for path in saved_paths
            if Path(path).is_file() and Path(path).suffix.lower() in SUPPORTED_EXTENSIONS
        ]
        self.refresh_library_list()
        self.save_library_settings()

    def save_library_settings(self) -> None:
        from PySide6.QtCore import QSettings

        settings = QSettings("VoiceBridge", "VoiceBridge")
        settings.setValue("sound_library", self.library_paths)

    def refresh_library_list(self) -> None:
        self.library_list.clear()
        for path in self.library_paths:
            item = QListWidgetItem(Path(path).name)
            item.setToolTip(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.library_list.addItem(item)

    def add_library_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Add recordings to your sound library",
            str(Path.home()),
            "Audio files (*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma *.aiff *.aif);;All files (*.*)",
        )
        if not paths:
            return
        added = 0
        for path in paths:
            if Path(path).suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            normalized = str(Path(path).resolve())
            if normalized not in self.library_paths:
                self.library_paths.append(normalized)
                added += 1
        self.refresh_library_list()
        self.save_library_settings()
        self.signal_label.setText(
            f"●  Added {added} recording(s) · {len(self.library_paths)} in library"
        )

    def remove_library_files(self) -> None:
        selected = self.library_list.selectedItems()
        if not selected:
            return
        paths = {
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in selected
        }
        self.library_paths = [path for path in self.library_paths if path not in paths]
        self.refresh_library_list()
        self.save_library_settings()

    def play_library_item(self, item: QListWidgetItem) -> None:
        path = str(item.data(Qt.ItemDataRole.UserRole))
        if not path:
            return
        if self.current_path == path and self.engine.audio is not None:
            self.play_pause()
        else:
            self.load_file(path)
            # Decoding is asynchronous; playback starts from on_file_loaded.
            self._play_after_load = True

    def choose_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose a voice recording",
            str(Path.home()),
            "Audio files (*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma *.aiff *.aif);;All files (*.*)",
        )
        if path:
            self.load_file(path)

    def load_file(self, path: str) -> None:
        if Path(path).suffix.lower() not in SUPPORTED_EXTENSIONS:
            QMessageBox.warning(self, "Unsupported file", "Choose an MP3, WAV, M4A, AAC, FLAC, OGG, WMA, or AIFF file.")
            return
        if self.decode_worker is not None and self.decode_worker.isRunning():
            self._play_after_load = False
            QMessageBox.information(self, "Please wait", "An audio file is already being decoded.")
            return
        self.open_button.setEnabled(False)
        self.file_name.setText(Path(path).name)
        self.file_hint.setText("Decoding audio at 48 kHz…")
        self.signal_label.setText("●  Loading recording…")
        self.decode_worker = DecodeWorker(path)
        self.decode_worker.loaded.connect(self.on_file_loaded)
        self.decode_worker.failed.connect(self.on_file_failed)
        self.decode_worker.start()

    def on_file_loaded(self, audio: np.ndarray, path: str) -> None:
        self.engine.load(audio)
        self.current_path = path
        duration = audio.size / SAMPLE_RATE
        self.file_name.setText(Path(path).name)
        self.file_hint.setText(f"Ready · {format_time(duration)} · Converted to 48 kHz mono")
        self.total_label.setText(format_time(duration))
        self.elapsed_label.setText("00:00")
        self.seek_slider.setValue(0)
        self.seek_slider.setEnabled(True)
        self.open_button.setEnabled(True)
        self.play_button.setText("▶   Play recording")
        self.route_status.setText("Recording ready. Press Play to send it to the virtual microphone. Pausing or stopping returns the live mic automatically.")
        self.signal_label.setText("●  Recording ready")
        if self._play_after_load:
            self._play_after_load = False
            if not self.engine.connected:
                self.toggle_connection()
            if self.engine.connected:
                self.engine.play()
                self.play_button.setText("Ⅱ   Pause · live mic on pause")

    def on_file_failed(self, error: str) -> None:
        self.open_button.setEnabled(True)
        self.file_hint.setText("Could not load this recording")
        self.signal_label.setText("●  File decode failed")
        QMessageBox.critical(self, "Could not load audio", error)

    def play_pause(self) -> None:
        state, _, total, _ = self.engine.snapshot()
        selected = self.library_list.currentItem()
        selected_path = str(selected.data(Qt.ItemDataRole.UserRole)) if selected else ""
        if selected_path and selected_path != self.current_path:
            self._play_after_load = True
            self.load_file(selected_path)
            return
        if total == 0:
            if selected_path:
                self._play_after_load = True
                self.load_file(selected_path)
                return
            QMessageBox.information(self, "No recording", "Choose or add an audio file first.")
            return
        if not self.engine.connected:
            self.toggle_connection()
            if not self.engine.connected:
                return
        try:
            if state == "playing":
                self.engine.pause()
                self.play_button.setText("▶   Resume recording")
            else:
                self.engine.play()
                self.play_button.setText("Ⅱ   Pause · live mic on pause")
        except Exception as exc:
            QMessageBox.warning(self, "Playback", str(exc))

    def stop_playback(self) -> None:
        self.engine.stop()
        self.play_button.setText("▶   Play recording")
        self.refresh_transport()

    def change_volume(self, value: int) -> None:
        self.engine.set_volume(value / 100.0)
        self.volume_value.setText(f"{value}%")

    def begin_seek(self) -> None:
        self._seeking = True

    def finish_seek(self) -> None:
        self.engine.seek(self.seek_slider.value() / 1000.0)
        self._seeking = False
        self.refresh_transport()

    def refresh_transport(self) -> None:
        state, position, total, connected = self.engine.snapshot()
        if total:
            duration = total / SAMPLE_RATE
            elapsed = position / SAMPLE_RATE
            self.elapsed_label.setText(format_time(elapsed))
            if not self._seeking:
                self.seek_slider.setValue(int((position / total) * 1000))
            if state == "playing":
                self.play_button.setText("Ⅱ   Pause · live mic on pause")
                self.route_status.setText("<b>Recording → Meet microphone.</b> Your live mic is muted during playback unless the mix option is enabled.")
            else:
                self.play_button.setText("▶   Resume recording" if state == "paused" else "▶   Play recording")
                self.route_status.setText("<b>Live microphone → Meet microphone.</b> Your recording is paused or stopped, so you can answer questions naturally.")
        if not connected:
            self.route_status.setText("Audio devices are disconnected. Connect them before using VoiceBridge in Meet.")

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if urls:
            local_paths = [
                url.toLocalFile()
                for url in urls
                if url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in SUPPORTED_EXTENSIONS
            ]
            if local_paths:
                for path in local_paths:
                    normalized = str(Path(path).resolve())
                    if normalized not in self.library_paths:
                        self.library_paths.append(normalized)
                self.refresh_library_list()
                self.save_library_settings()
                self.load_file(local_paths[0])
                event.acceptProposedAction()

    def closeEvent(self, event) -> None:
        self.timer.stop()
        self.engine.disconnect()
        if self.decode_worker is not None and self.decode_worker.isRunning():
            self.decode_worker.wait(2000)
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("VoiceBridge")
    window = VoiceBridgeWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
