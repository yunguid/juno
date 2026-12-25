"""Hardware-free tests for server.audio and server.player."""
from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace

import mido

from server.audio import AudioCapture, AudioConfig, _select_input_device_index
from server.models import Layer, Note, Sample, SoundType
from server.player import SamplePlayer


class _FakeSD:
    def __init__(self, devices: list[dict], default_in: int | None = 0):
        self._devices = devices
        self.default = SimpleNamespace(device=(default_in, 1))

    def query_devices(self, idx: int | None = None):
        if idx is None:
            return self._devices
        return self._devices[idx]


def test_select_input_device_refuses_silent_mic_fallback() -> None:
    fake_sd = _FakeSD(
        [
            {"name": "MacBook Pro Microphone", "max_input_channels": 1},
            {"name": "MacBook Pro Speakers", "max_input_channels": 0},
        ],
        default_in=0,
    )
    # Without explicit allow_default_fallback, missing MONTAGE returns None (no mic spy!)
    assert (
        _select_input_device_index(
            fake_sd,
            required_channels=8,
            device_index=None,
            device_name_substring="MONTAGE",
            allow_default_fallback=False,
        )
        is None
    )
    # Explicit opt-in allows fallback
    assert (
        _select_input_device_index(
            fake_sd,
            required_channels=8,
            device_index=None,
            device_name_substring="MONTAGE",
            allow_default_fallback=True,
        )
        == 0
    )


def test_select_input_device_matches_montage_channels() -> None:
    fake_sd = _FakeSD(
        [
            {"name": "MacBook Pro Microphone", "max_input_channels": 1},
            {"name": "MONTAGE M Audio", "max_input_channels": 8},
        ],
        default_in=0,
    )
    assert (
        _select_input_device_index(
            fake_sd,
            required_channels=8,
            device_index=None,
            device_name_substring="MONTAGE",
            allow_default_fallback=False,
        )
        == 1
    )


def test_audio_reader_loop_trims_backlog_without_qsize() -> None:
    capture = AudioCapture(AudioConfig(max_backlog_chunks=1))
    capture._capturing = True

    class _NoQsizeQueue:
        def __init__(self, items: list[bytes]):
            self._q: queue.Queue[bytes] = queue.Queue()
            for item in items:
                self._q.put(item)

        def get(self, timeout: float = 0.1) -> bytes:
            return self._q.get(timeout=timeout)

        def get_nowait(self) -> bytes:
            return self._q.get_nowait()

        def qsize(self) -> int:
            raise NotImplementedError("macOS does not implement sem_getvalue")

    chunks = [bytes([i] * 8) for i in range(6)]
    received: list[bytes] = []

    def on_chunk(data: bytes) -> None:
        received.append(data)
        if data == chunks[-1]:
            capture._capturing = False

    capture.add_callback(on_chunk)
    capture._audio_queue = _NoQsizeQueue(chunks)

    thread = threading.Thread(target=capture._reader_loop, daemon=True)
    thread.start()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert received
    assert received[-1] == chunks[-1]
    assert len(received) < len(chunks)
    assert capture.dropped_chunks > 0


def test_audio_capture_refcount_lifecycle(monkeypatch) -> None:
    capture = AudioCapture()
    calls: list[str] = []

    def fake_start() -> bool:
        calls.append("start")
        capture._capturing = True
        return True

    def fake_stop() -> None:
        calls.append("stop")
        capture._capturing = False

    monkeypatch.setattr(capture, "start", fake_start)
    monkeypatch.setattr(capture, "stop", fake_stop)

    assert capture.retain_capture() is True
    assert capture.retain_capture() is True
    assert calls == ["start"]

    capture.release_capture()
    assert calls == ["start"]
    assert capture.is_capturing() is True

    capture.release_capture()
    assert calls == ["start", "stop"]
    assert capture.is_capturing() is False


class _FakeMidiPort:
    def __init__(self) -> None:
        self.messages: list[mido.Message] = []
        self.closed = False

    def send(self, msg: mido.Message) -> None:
        if self.closed:
            raise RuntimeError("Port already closed")
        self.messages.append(msg)

    def close(self) -> None:
        self.closed = True


def test_player_connect_matches_macos_port1(monkeypatch) -> None:
    fake_port = _FakeMidiPort()
    monkeypatch.setattr(mido, "get_output_names", lambda: ["IAC Driver Bus 1", "MONTAGE M 2 Port1"])
    monkeypatch.setattr(mido, "open_output", lambda name: fake_port)

    player = SamplePlayer()
    assert player.connect() is True
    assert player.port_name == "MONTAGE M 2 Port1"
    player.disconnect()
    assert fake_port.closed is True


def test_player_compile_orders_note_off_before_note_on_and_handles_callbacks() -> None:
    fake_port = _FakeMidiPort()
    player = SamplePlayer()
    player.port = fake_port

    sample = Sample(
        id="p-1",
        name="Timing Test",
        bpm=200,  # fast so play_sync finishes in <0.25s
        bars=1,
        layers=[
            Layer(
                id="lead-1",
                name="Lead",
                sound=SoundType.LEAD,
                notes=[
                    Note(pitch="C4", start=0.0, duration=0.2, velocity=90),
                    Note(pitch="C4", start=0.2, duration=0.2, velocity=95),
                ],
            )
        ],
    )

    events = player._compile_sample(sample)
    at_boundary = [e for e in events if abs(e.time - 0.06) < 1e-6 and e.message.type in ("note_off", "note_on")]
    assert [e.message.type for e in at_boundary] == ["note_off", "note_on"]

    started = threading.Event()
    completed = threading.Event()
    player.play_sync(sample, on_started=started.set)
    assert started.is_set()
    assert any(m.type == "note_on" for m in fake_port.messages)

    # Natural finish fires on_complete
    player.play(sample, on_complete=completed.set)
    assert completed.wait(timeout=2.0)

    # Aborted play does NOT fire on_complete
    aborted_complete = threading.Event()
    slow_sample = sample.model_copy(update={"bpm": 40})
    player.play(slow_sample, on_complete=aborted_complete.set)
    time.sleep(0.05)
    player.stop()
    time.sleep(0.08)
    assert not aborted_complete.is_set()
