"""Audio capture and streaming from Montage USB audio.

Audio backends can behave differently under Uvicorn (reload/workers/threads).
To keep capture reliable, we run capture in a separate process (spawn start
method) and forward chunks to the main process via a queue.
"""

from __future__ import annotations

import io
import multiprocessing
import os
import queue
import subprocess
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from .logger import get_logger

log = get_logger("audio")


def _env_int(name: str) -> int | None:
    value = os.getenv(name)
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes"}


def _select_input_device_index(
    sd,
    *,
    required_channels: int,
    device_index: int | None,
    device_name_substring: str,
    allow_default_fallback: bool = False,
) -> int | None:
    devices = sd.query_devices()

    if device_index is not None:
        if 0 <= device_index < len(devices):
            return device_index
        return None

    needle = device_name_substring.strip().upper() if device_name_substring else ""
    if needle:
        for i, d in enumerate(devices):
            if (
                needle in str(d.get("name", "")).upper()
                and int(d.get("max_input_channels", 0) or 0) >= required_channels
            ):
                return i
        for i, d in enumerate(devices):
            if (
                needle in str(d.get("name", "")).upper()
                and int(d.get("max_input_channels", 0) or 0) > 0
            ):
                return i

    if not allow_default_fallback:
        return None

    try:
        default_in = sd.default.device[0]
    except (AttributeError, IndexError, TypeError):
        default_in = None
    if (
        isinstance(default_in, int)
        and 0 <= default_in < len(devices)
        and int(devices[default_in].get("max_input_channels", 0) or 0) > 0
    ):
        return default_in

    for i, d in enumerate(devices):
        if int(d.get("max_input_channels", 0) or 0) > 0:
            return i
    return None


def _audio_capture_process(
    device_name_substring: str,
    device_index: int | None,
    sample_rate: int,
    channels: int,
    chunk_frames: int,
    audio_queue: multiprocessing.Queue,
    stop_event: multiprocessing.Event,
    ready_event: multiprocessing.Event | None = None,
    status_queue: multiprocessing.Queue | None = None,
) -> None:
    """Runs in a separate process to capture audio chunks as int16 stereo bytes."""

    def _emit_status(payload: dict[str, object]) -> None:
        if status_queue is None:
            return
        try:
            status_queue.put_nowait(payload)
        except (queue.Full, OSError, ValueError):
            log.debug("Failed to push capture status payload")

    try:
        import sounddevice as sd
    except ImportError as exc:
        log.error("Audio capture process: sounddevice not available: %s", exc)
        _emit_status({"ok": False, "error": f"sounddevice not available: {exc}"})
        return

    env_device_index = _env_int("JUNO_AUDIO_DEVICE_INDEX")
    env_device_substring = os.getenv("JUNO_AUDIO_DEVICE_SUBSTRING")
    resolved_device_index = env_device_index if env_device_index is not None else device_index
    resolved_substring = (env_device_substring or device_name_substring or "MONTAGE").strip()
    allow_fallback = _env_bool("JUNO_ALLOW_DEFAULT_MIC", default=False)

    log.info("Starting audio capture process (pid=%d)", os.getpid())

    try:
        device_id = _select_input_device_index(
            sd,
            required_channels=channels,
            device_index=resolved_device_index,
            device_name_substring=resolved_substring,
            allow_default_fallback=allow_fallback,
        )
        if device_id is None:
            devices = sd.query_devices()
            names = [d.get("name", "<unknown>") for d in devices]
            log.warning("No matching audio input device found. Devices: %s", names)
            _emit_status({"ok": False, "error": f"No matching audio device for '{resolved_substring}'"})
            return

        device_info = sd.query_devices(device_id)
        max_in = int(device_info.get("max_input_channels", 0) or 0)
        if max_in <= 0:
            log.warning("Selected audio device has no inputs: %s", device_info)
            _emit_status({"ok": False, "error": "Selected device has no input channels"})
            return
        if max_in < channels:
            log.warning(
                "Audio device has %d input channels, requested %d; using %d",
                max_in,
                channels,
                max_in,
            )
            channels = max_in

        device_name = str(device_info.get("name") or f"device:{device_id}")
        log.info("Capturing audio from device %d: %s", device_id, device_name)

        chunk_count = 0
        with sd.InputStream(
            samplerate=sample_rate,
            channels=channels,
            device=device_id,
            dtype="int16",
            blocksize=chunk_frames,
        ) as stream:
            _emit_status({"ok": True, "device_name": device_name})
            if ready_event is not None:
                ready_event.set()

            while not stop_event.is_set():
                data, overflowed = stream.read(chunk_frames)
                chunk_count += 1

                if chunk_count % 200 == 1:
                    peak = 0.0
                    if len(data):
                        peak_i16 = int(np.max(np.abs(data.astype(np.int32))))
                        peak = float(peak_i16) / 32767.0
                    log.debug(
                        "Capture chunk %d: peak=%.6f overflow=%s",
                        chunk_count,
                        peak,
                        overflowed,
                    )

                if data.shape[1] >= 2:
                    stereo = data[:, :2]
                else:
                    stereo = np.repeat(data, 2, axis=1)

                try:
                    audio_queue.put_nowait(np.ascontiguousarray(stereo).tobytes())
                except queue.Full:
                    log.debug("Audio capture queue full; dropping chunk %d", chunk_count)
                except (OSError, ValueError):
                    break

    except (sd.PortAudioError, OSError, RuntimeError, ValueError) as exc:
        log.error("Audio capture process error: %s", exc)
        if ready_event is None or not ready_event.is_set():
            _emit_status({"ok": False, "error": str(exc)})

    log.info("Audio capture process stopped")


def _audio_record_process(
    device_name_substring: str,
    device_index: int | None,
    duration_sec: float,
    sample_rate: int,
    channels: int,
    result_queue: multiprocessing.Queue,
) -> None:
    """Runs in a separate process to record a stereo WAV and return bytes."""
    try:
        import sounddevice as sd
    except ImportError as exc:
        log.error("Record process: sounddevice not available: %s", exc)
        result_queue.put(None)
        return

    env_device_index = _env_int("JUNO_AUDIO_DEVICE_INDEX")
    env_device_substring = os.getenv("JUNO_AUDIO_DEVICE_SUBSTRING")
    resolved_device_index = env_device_index if env_device_index is not None else device_index
    resolved_substring = (env_device_substring or device_name_substring or "MONTAGE").strip()
    allow_fallback = _env_bool("JUNO_ALLOW_DEFAULT_MIC", default=False)

    try:
        device_id = _select_input_device_index(
            sd,
            required_channels=channels,
            device_index=resolved_device_index,
            device_name_substring=resolved_substring,
            allow_default_fallback=allow_fallback,
        )
        if device_id is None:
            result_queue.put(None)
            return

        device_info = sd.query_devices(device_id)
        max_in = int(device_info.get("max_input_channels", 0) or 0)
        if max_in <= 0:
            result_queue.put(None)
            return
        channels = min(channels, max_in)

        frames = int(duration_sec * sample_rate)
        log.info("Recording %.2fs from device %d...", duration_sec, device_id)
        recording = sd.rec(
            frames,
            samplerate=sample_rate,
            channels=channels,
            device=device_id,
            dtype=np.float32,
        )
        sd.wait()

        stereo = recording[:, :2] if recording.shape[1] >= 2 else np.repeat(recording, 2, axis=1)
        stereo = np.clip(stereo, -1.0, 1.0)
        audio_int16 = (stereo * 32767.0).astype(np.int16)

        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, "wb") as wav_file:
            wav_file.setnchannels(2)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(audio_int16.tobytes())

        wav_buffer.seek(0)
        result_queue.put(wav_buffer.read())

    except (sd.PortAudioError, OSError, RuntimeError, ValueError) as exc:
        log.error("Record process error: %s", exc)
        result_queue.put(None)


@dataclass
class AudioConfig:
    """Audio capture configuration."""

    alsa_device: str = "hw:2,0"
    device_name_substring: str = "MONTAGE"
    device_index: int | None = None
    sample_rate: int = 44100
    capture_channels: int = 8
    output_channels: int = 2
    chunk_frames: int = 512  # ~12ms at 44100Hz for lower latency
    max_backlog_chunks: int = 2  # Fewer chunks = lower latency, slight jitter risk

    def __post_init__(self) -> None:
        env_chunk = _env_int("JUNO_AUDIO_CHUNK_FRAMES")
        if env_chunk is not None and env_chunk > 0:
            self.chunk_frames = env_chunk
        env_backlog = _env_int("JUNO_AUDIO_MAX_BACKLOG_CHUNKS")
        if env_backlog is not None and env_backlog > 0:
            self.max_backlog_chunks = env_backlog


class AudioCapture:
    """Captures Montage USB audio in a separate process and dispatches chunks to callbacks."""

    def __init__(self, config: AudioConfig | None = None):
        self.config = config or AudioConfig()
        self._capturing = False
        self._callbacks: list[Callable[[bytes], None]] = []
        self._callbacks_lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._consumer_count = 0
        self._capture_process: multiprocessing.Process | None = None
        self._audio_queue: multiprocessing.Queue | None = None
        self._stop_event: multiprocessing.Event | None = None
        self._reader_thread: threading.Thread | None = None
        self._chunk_count = 0
        self.dropped_chunks = 0
        self.active_device_name: str | None = None

    def get_status_device(self) -> str | None:
        """Return the active audio device name, or matched input device if available."""
        if self.active_device_name:
            return self.active_device_name

        try:
            import sounddevice as sd
        except ImportError:
            return None

        env_device_index = _env_int("JUNO_AUDIO_DEVICE_INDEX")
        env_device_substring = os.getenv("JUNO_AUDIO_DEVICE_SUBSTRING")
        resolved_device_index = (
            env_device_index if env_device_index is not None else self.config.device_index
        )
        resolved_substring = (
            env_device_substring or self.config.device_name_substring or "MONTAGE"
        ).strip()
        allow_fallback = _env_bool("JUNO_ALLOW_DEFAULT_MIC", default=False)

        try:
            device_id = _select_input_device_index(
                sd,
                required_channels=self.config.capture_channels,
                device_index=resolved_device_index,
                device_name_substring=resolved_substring,
                allow_default_fallback=allow_fallback,
            )
            if device_id is None:
                return None
            device_info = sd.query_devices(device_id)
            name = device_info.get("name")
            return str(name) if name else f"device:{device_id}"
        except (sd.PortAudioError, OSError, RuntimeError, ValueError):
            return None

    def list_devices(self) -> list[str]:
        """List available audio devices (arecord when available, else sounddevice)."""
        try:
            result = subprocess.run(
                ["arecord", "-l"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                devices = [
                    line.strip()
                    for line in result.stdout.splitlines()
                    if "card" in line.lower()
                ]
                if devices:
                    return devices
        except (FileNotFoundError, OSError, subprocess.SubprocessError):
            log.debug("arecord unavailable; falling back to sounddevice")

        try:
            import sounddevice as sd
        except ImportError as exc:
            return [f"Error listing devices: {exc}"]

        try:
            devices = []
            for i, d in enumerate(sd.query_devices()):
                in_ch = d.get("max_input_channels", 0)
                out_ch = d.get("max_output_channels", 0)
                if not in_ch and not out_ch:
                    continue
                devices.append(f"{i}: {d.get('name')} (in={in_ch} out={out_ch})")
            return devices or ["No sounddevice devices found"]
        except (sd.PortAudioError, OSError, RuntimeError, ValueError) as exc:
            return [f"Error listing devices: {exc}"]

    def add_callback(self, callback: Callable[[bytes], None]) -> None:
        with self._callbacks_lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def remove_callback(self, callback: Callable[[bytes], None]) -> None:
        with self._callbacks_lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def _reader_loop(self) -> None:
        log.debug("Audio reader thread started")
        max_keep = max(1, self.config.max_backlog_chunks + 1)

        while self._capturing:
            audio_queue = self._audio_queue
            if audio_queue is None:
                break

            try:
                first_chunk = audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError):
                break

            # Drain any queued backlog without calling qsize() (unsupported on macOS),
            # keeping only the freshest chunks.
            recent: deque[bytes] = deque([first_chunk], maxlen=max_keep)
            drained = 1
            while True:
                try:
                    extra_chunk = audio_queue.get_nowait()
                except queue.Empty:
                    break
                except (EOFError, OSError, ValueError):
                    break
                drained += 1
                recent.append(extra_chunk)

            if drained > len(recent):
                self.dropped_chunks += drained - len(recent)

            for audio_bytes in recent:
                if not self._capturing:
                    break

                self._chunk_count += 1
                with self._callbacks_lock:
                    callbacks_snapshot = list(self._callbacks)

                if self._chunk_count % 200 == 1:
                    audio_int16 = np.frombuffer(audio_bytes, dtype=np.int16)
                    peak = (
                        float(np.max(np.abs(audio_int16.astype(np.int32)))) / 32767.0
                        if len(audio_int16)
                        else 0.0
                    )
                    log.debug(
                        "Audio chunk %d: peak=%.6f callbacks=%d dropped=%d",
                        self._chunk_count,
                        peak,
                        len(callbacks_snapshot),
                        self.dropped_chunks,
                    )

                for callback in callbacks_snapshot:
                    try:
                        callback(audio_bytes)
                    except (
                        ArithmeticError,
                        AttributeError,
                        BufferError,
                        LookupError,
                        OSError,
                        RuntimeError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        log.warning("Audio callback error: %s", exc)

        log.debug("Audio reader thread stopped")

    def retain_capture(self) -> bool:
        """Increment active audio consumer count, starting capture on 0 -> 1."""
        with self._lifecycle_lock:
            if self._consumer_count == 0 or not self._capturing:
                if not self._capturing and not self.start():
                    return False
            self._consumer_count += 1
            return True

    def release_capture(self) -> None:
        """Decrement active audio consumer count, stopping capture on 1 -> 0."""
        with self._lifecycle_lock:
            if self._consumer_count <= 0:
                return
            self._consumer_count -= 1
            if self._consumer_count == 0:
                self.stop()

    def start(self) -> bool:
        with self._lifecycle_lock:
            if self._capturing:
                if self._capture_process is not None and self._capture_process.is_alive():
                    return True
                self.stop()

            status_queue: multiprocessing.Queue | None = None
            try:
                ctx = multiprocessing.get_context("spawn")
                self._audio_queue = ctx.Queue(maxsize=32)
                self._stop_event = ctx.Event()
                ready_event = ctx.Event()
                status_queue = ctx.Queue(maxsize=4)

                self._capture_process = ctx.Process(
                    target=_audio_capture_process,
                    args=(
                        self.config.device_name_substring,
                        self.config.device_index,
                        self.config.sample_rate,
                        self.config.capture_channels,
                        self.config.chunk_frames,
                        self._audio_queue,
                        self._stop_event,
                        ready_event,
                        status_queue,
                    ),
                    daemon=True,
                )
                self._capture_process.start()

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if ready_event.wait(timeout=0.05):
                        break
                    if self._capture_process.exitcode is not None:
                        break

                status: dict[str, object] = {}
                try:
                    raw_status = status_queue.get(timeout=0.2)
                    if isinstance(raw_status, dict):
                        status = raw_status
                except queue.Empty:
                    log.debug("No status payload received from audio capture process")
                except (EOFError, OSError, ValueError):
                    log.debug("Audio status queue closed before reading status")

                if not ready_event.is_set() or self._capture_process.exitcode is not None:
                    err_detail = status.get("error") or (
                        f"exitcode={self._capture_process.exitcode}"
                    )
                    log.warning("Audio capture failed to start (%s)", err_detail)
                    self.stop()
                    return False

                device_name = status.get("device_name")
                self.active_device_name = str(device_name) if device_name else None
                self._capturing = True
                self._chunk_count = 0
                self.dropped_chunks = 0
                self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
                self._reader_thread.start()
                log.info(
                    "Audio capture started on device: %s",
                    self.active_device_name or "unknown",
                )
                return True

            except (OSError, RuntimeError, ValueError) as exc:
                log.error("Failed to start audio capture: %s", exc)
                self.stop()
                return False
            finally:
                if status_queue is not None:
                    status_queue.cancel_join_thread()
                    status_queue.close()

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._capturing = False
            self._consumer_count = 0
            self.active_device_name = None

            if self._stop_event is not None:
                self._stop_event.set()

            proc = self._capture_process
            self._capture_process = None
            if proc is not None:
                proc.join(timeout=2.0)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=1.0)

            reader = self._reader_thread
            self._reader_thread = None
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=2.0)

            audio_queue = self._audio_queue
            self._audio_queue = None
            if audio_queue is not None:
                audio_queue.cancel_join_thread()
                audio_queue.close()

            self._stop_event = None
            log.info("Audio capture stopped")

    def is_capturing(self) -> bool:
        return self._capturing

    def record(self, duration: float, extra_time: float = 0.5) -> bytes | None:
        total_duration = duration + extra_time
        ctx = multiprocessing.get_context("spawn")
        result_queue = ctx.Queue()
        proc = ctx.Process(
            target=_audio_record_process,
            args=(
                self.config.device_name_substring,
                self.config.device_index,
                total_duration,
                self.config.sample_rate,
                self.config.capture_channels,
                result_queue,
            ),
            daemon=True,
        )

        try:
            proc.start()

            # Read from the queue BEFORE joining the process to prevent pipe deadlock
            # when the WAV payload exceeds the OS pipe buffer (~64 KB).
            try:
                result = result_queue.get(timeout=total_duration + 10)
            except queue.Empty:
                log.error("Audio recording timed out after %.2fs", total_duration + 10)
                result = None

            proc.join(timeout=5.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=1.0)

            return result if isinstance(result, bytes) else None

        except (OSError, RuntimeError, ValueError) as exc:
            log.error("Recording failed: %s", exc)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=1.0)
            return None
        finally:
            result_queue.cancel_join_thread()
            result_queue.close()


@lru_cache(maxsize=1)
def get_audio_capture() -> AudioCapture:
    return AudioCapture()
