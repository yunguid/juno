"""Sample player engine - converts Sample to MIDI and plays on M8X"""

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import mido

from .logger import get_logger
from .models import SOUND_CHANNELS, Patch, Sample, SoundType, note_to_midi

log = get_logger("player")

# Port name patterns for different platforms (matched with 'in' check)
MIDI_PORT_PATTERNS = [
    "MONTAGE M",  # Matches any MONTAGE M port
]
MIDI_SUBPORT_PATTERNS = (
    "MIDI 1",  # Linux ALSA MIDI port
    "Port1",  # macOS CoreMIDI port
)

# Tie-break ordering for MIDI events at identical timestamps
ORDER_SETUP = 0
ORDER_NOTE_OFF = 1
ORDER_NOTE_ON = 2


@dataclass
class ScheduledEvent:
    """A MIDI event scheduled at a specific time"""

    time: float  # Time in seconds from start
    message: mido.Message
    order: int = ORDER_SETUP


class SamplePlayer:
    """Plays samples on the Yamaha M8X"""

    def __init__(self, port_name: str | None = None):
        self.port_name = port_name
        self.port: mido.ports.BaseOutput | None = None
        self._port_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._playing = False
        self._play_thread: threading.Thread | None = None
        self._current_position: float = 0.0  # Current playback position in seconds

    def _send(self, message: mido.Message) -> bool:
        """Thread-safe MIDI send helper."""
        with self._port_lock:
            if self.port is None:
                return False
            self.port.send(message)
            return True

    def list_ports(self) -> list[str]:
        """List available MIDI output ports"""
        try:
            return list(mido.get_output_names())
        except (OSError, RuntimeError, ImportError) as exc:
            log.warning("Unable to enumerate MIDI output ports: %s", exc)
            return []

    def connect(self) -> bool:
        """Connect to the MIDI port (auto-detect if not specified)"""
        available = self.list_ports()
        env_port = (os.getenv("JUNO_MIDI_PORT") or "").strip() or None
        explicit_port = self.port_name or env_port

        with self._port_lock:
            if explicit_port:
                try:
                    log.debug("Attempting to connect to MIDI port: %s", explicit_port)
                    self.port = mido.open_output(explicit_port)
                    self.port_name = explicit_port
                    log.info("MIDI connected: %s", explicit_port)
                    self._init_parts()
                    return True
                except (OSError, RuntimeError, ValueError, ImportError) as exc:
                    log.error("Failed to connect to %s: %s", explicit_port, exc)
                    return False

            # Auto-detect by matching port name patterns (ALSA MIDI 1 or macOS CoreMIDI Port1)
            for pattern in MIDI_PORT_PATTERNS:
                for port_name in available:
                    if pattern in port_name and any(
                        sub in port_name for sub in MIDI_SUBPORT_PATTERNS
                    ):
                        try:
                            log.debug("Attempting to connect to MIDI port: %s", port_name)
                            self.port = mido.open_output(port_name)
                            self.port_name = port_name
                            log.info("MIDI connected: %s", port_name)
                            self._init_parts()
                            return True
                        except (OSError, RuntimeError, ValueError, ImportError) as exc:
                            log.error("Failed to connect to %s: %s", port_name, exc)

            log.error("No MONTAGE found. Available ports: %s", available)
            return False

    def _init_parts(self) -> None:
        """Initialize parts on connection - disable Kbd Ctrl for channels 0-2"""
        for part in range(3):  # Parts 1-3 (Bass, Pad, Lead)
            self._disable_kbd_ctrl(part)
        log.info("Disabled Kbd Ctrl for parts 1-3")

    def disconnect(self) -> None:
        """Stop playback and disconnect from the MIDI port"""
        self.stop()
        with self._port_lock:
            if self.port is not None:
                try:
                    self.port.close()
                except (OSError, RuntimeError) as exc:
                    log.warning("Error closing MIDI port: %s", exc)
                self.port = None

    def is_connected(self) -> bool:
        """Check if connected to MIDI port"""
        with self._port_lock:
            return self.port is not None

    def panic(self) -> None:
        """Kill all notes on all channels immediately"""
        with self._port_lock:
            if self.port is None:
                return
            log.debug("MIDI panic: killing all notes")
            try:
                for ch in range(16):
                    # CC 120: All Sound Off - immediately silences (ignores release)
                    self.port.send(
                        mido.Message("control_change", control=120, value=0, channel=ch)
                    )
                    # CC 123: All Notes Off - stops notes (respects release)
                    self.port.send(
                        mido.Message("control_change", control=123, value=0, channel=ch)
                    )
                    # CC 121: Reset All Controllers
                    self.port.send(
                        mido.Message("control_change", control=121, value=0, channel=ch)
                    )
                    # CC 64: Sustain Pedal Off
                    self.port.send(
                        mido.Message("control_change", control=64, value=0, channel=ch)
                    )
            except (OSError, RuntimeError) as exc:
                log.warning("MIDI panic send error: %s", exc)

    def send_program_change(
        self, channel: int, bank_msb: int, bank_lsb: int, program: int
    ) -> bool:
        """Send bank select and program change to a channel"""
        with self._port_lock:
            if self.port is None:
                return False

            log.info(
                "Program change: ch=%d bank=%d/%d prog=%d",
                channel,
                bank_msb,
                bank_lsb,
                program,
            )

            # Bank Select MSB (CC0)
            self.port.send(
                mido.Message("control_change", control=0, value=bank_msb, channel=channel)
            )
            # Bank Select LSB (CC32)
            self.port.send(
                mido.Message("control_change", control=32, value=bank_lsb, channel=channel)
            )
            # Program Change
            self.port.send(
                mido.Message("program_change", program=program, channel=channel)
            )

            # Disable Keyboard Control for this part to prevent routing issues
            self._disable_kbd_ctrl(channel)

            return True

    def _disable_kbd_ctrl(self, part: int) -> None:
        """
        Disable Keyboard Control for a part via SysEx.
        When Kbd Ctrl is ON, the part receives MIDI from the local keyboard
        which can interfere with external MIDI control.

        SysEx format (MODX/Montage): F0 43 10 7F 1C 07 31 0p 17 00 F7
        """
        with self._port_lock:
            if self.port is None or part > 7:
                return

            sysex_data = [
                0x43,  # Yamaha
                0x10,  # Device number
                0x7F,  # Model ID byte 1
                0x1C,  # Model ID byte 2
                0x07,  # Model ID byte 3
                0x31,  # High address (Part parameters)
                part,  # Mid address (Part number 0-7)
                0x17,  # Low address (Keyboard Control Switch)
                0x00,  # Data: OFF
            ]

            try:
                self.port.send(mido.Message("sysex", data=sysex_data))
                log.debug("Disabled Kbd Ctrl for part %d", part + 1)
            except (OSError, RuntimeError, ValueError) as exc:
                log.warning("Failed to send Kbd Ctrl SysEx for part %d: %s", part, exc)

    def select_patch(self, sound_type: SoundType, patch: Patch) -> bool:
        """Select a patch for a sound type channel"""
        channel = SOUND_CHANNELS[sound_type]
        return self.send_program_change(
            channel,
            patch.bank_msb,
            patch.bank_lsb,
            patch.program,
        )

    def preview_patch(self, sound_type: SoundType, patch: Patch) -> None:
        """Preview a patch by selecting it and playing a test phrase"""
        if not self.select_patch(sound_type, patch):
            return

        channel = SOUND_CHANNELS[sound_type]

        # Small delay after program change to let synth switch
        time.sleep(0.05)

        if sound_type == SoundType.BASS:
            notes = [(36, 0.3), (40, 0.3), (43, 0.3)]  # C2, E2, G2
        elif sound_type == SoundType.PAD:
            chord = [60, 64, 67]  # C4 major chord
            for note in chord:
                self._send(
                    mido.Message("note_on", note=note, velocity=80, channel=channel)
                )
            time.sleep(1.0)
            for note in chord:
                self._send(
                    mido.Message("note_off", note=note, velocity=0, channel=channel)
                )
            return
        else:  # LEAD
            notes = [(72, 0.15), (76, 0.15), (79, 0.15), (84, 0.3)]  # C5, E5, G5, C6

        for midi_note, duration in notes:
            self._send(
                mido.Message("note_on", note=midi_note, velocity=80, channel=channel)
            )
            time.sleep(duration)
            self._send(
                mido.Message("note_off", note=midi_note, velocity=0, channel=channel)
            )

    def _compile_sample(self, sample: Sample) -> list[ScheduledEvent]:
        """Convert a Sample to a list of scheduled MIDI events"""
        from .patches import get_patch_by_id

        events: list[ScheduledEvent] = []
        beat_duration = 60.0 / sample.bpm

        for layer in sample.layers:
            if layer.muted:
                continue

            channel = SOUND_CHANNELS[layer.sound]

            # Send program change if patch is specified
            if layer.patch_id:
                patch = get_patch_by_id(layer.patch_id)
                if patch:
                    events.append(
                        ScheduledEvent(
                            time=0.0,
                            message=mido.Message(
                                "control_change",
                                control=0,
                                value=patch.bank_msb,
                                channel=channel,
                            ),
                            order=ORDER_SETUP,
                        )
                    )
                    events.append(
                        ScheduledEvent(
                            time=0.0,
                            message=mido.Message(
                                "control_change",
                                control=32,
                                value=patch.bank_lsb,
                                channel=channel,
                            ),
                            order=ORDER_SETUP,
                        )
                    )
                    events.append(
                        ScheduledEvent(
                            time=0.0,
                            message=mido.Message(
                                "program_change",
                                program=patch.program,
                                channel=channel,
                            ),
                            order=ORDER_SETUP,
                        )
                    )

            # Set layer volume (CC7)
            events.append(
                ScheduledEvent(
                    time=0.0,
                    message=mido.Message(
                        "control_change",
                        control=7,
                        value=layer.volume,
                        channel=channel,
                    ),
                    order=ORDER_SETUP,
                )
            )

            # Set portamento (glide) settings (CC65 / CC5)
            events.append(
                ScheduledEvent(
                    time=0.0,
                    message=mido.Message(
                        "control_change",
                        control=65,
                        value=127 if layer.portamento else 0,
                        channel=channel,
                    ),
                    order=ORDER_SETUP,
                )
            )
            if layer.portamento:
                events.append(
                    ScheduledEvent(
                        time=0.0,
                        message=mido.Message(
                            "control_change",
                            control=5,
                            value=layer.portamento_time,
                            channel=channel,
                        ),
                        order=ORDER_SETUP,
                    )
                )

            for note in layer.notes:
                start_time = note.start * beat_duration
                end_time = (note.start + note.duration) * beat_duration

                pitches = note.pitch if isinstance(note.pitch, list) else [note.pitch]
                for pitch_name in pitches:
                    midi_note = note_to_midi(pitch_name)

                    events.append(
                        ScheduledEvent(
                            time=start_time,
                            message=mido.Message(
                                "note_on",
                                note=midi_note,
                                velocity=note.velocity,
                                channel=channel,
                            ),
                            order=ORDER_NOTE_ON,
                        )
                    )
                    events.append(
                        ScheduledEvent(
                            time=end_time,
                            message=mido.Message(
                                "note_off",
                                note=midi_note,
                                velocity=0,
                                channel=channel,
                            ),
                            order=ORDER_NOTE_OFF,
                        )
                    )

        # Stable sort: at identical timestamps, setup (0) < note_off (1) < note_on (2)
        events.sort(key=lambda e: (e.time, e.order))
        return events

    def play(
        self,
        sample: Sample,
        on_complete: Callable[[], None] | None = None,
        on_started: Callable[[], None] | None = None,
    ) -> None:
        """Play a sample (non-blocking)"""
        if not self.is_connected():
            raise RuntimeError("Not connected to MIDI port")

        self.stop()  # Stop any current playback

        events = self._compile_sample(sample)
        total_duration = sample.duration_seconds

        stop_evt = threading.Event()
        self._stop_event = stop_evt
        self._playing = True
        self._current_position = 0.0

        log.info(
            "Starting playback: %d MIDI events, %.1fs duration",
            len(events),
            total_duration,
        )

        def play_thread(
            complete_cb: Callable[[], None] | None,
            started_cb: Callable[[], None] | None,
            run_stop: threading.Event,
        ) -> None:
            events_sent = 0
            event_index = 0

            # Send tick-0 patch and CC setup before starting the note clock
            while (
                not run_stop.is_set()
                and event_index < len(events)
                and events[event_index].time <= 0.0
                and events[event_index].order == ORDER_SETUP
            ):
                msg = events[event_index].message
                if self._send(msg):
                    events_sent += 1
                    if msg.type == "control_change" and msg.control in (5, 65):
                        cc_name = (
                            "portamento_time" if msg.control == 5 else "portamento_on"
                        )
                        log.debug(
                            "MIDI: %s ch=%d value=%d", cc_name, msg.channel, msg.value
                        )
                event_index += 1

            if not run_stop.is_set() and started_cb is not None:
                started_cb()

            start_time = time.perf_counter()

            while not run_stop.is_set() and event_index < len(events):
                current_time = time.perf_counter() - start_time
                self._current_position = current_time

                while (
                    not run_stop.is_set()
                    and event_index < len(events)
                    and events[event_index].time <= current_time
                ):
                    msg = events[event_index].message
                    if self._send(msg):
                        events_sent += 1
                        if msg.type == "note_on" and msg.velocity > 0:
                            log.debug(
                                "MIDI: note_on ch=%d note=%d vel=%d",
                                msg.channel,
                                msg.note,
                                msg.velocity,
                            )
                    event_index += 1

                if event_index < len(events) and not run_stop.is_set():
                    time.sleep(0.001)

            # Wait for the full duration (for note releases)
            while (
                not run_stop.is_set()
                and (time.perf_counter() - start_time) < total_duration
            ):
                self._current_position = time.perf_counter() - start_time
                time.sleep(0.01)

            completed_naturally = not run_stop.is_set()
            self._playing = False
            self._current_position = 0.0
            log.info("Playback finished: sent %d events", events_sent)

            if completed_naturally and complete_cb is not None:
                complete_cb()

        self._play_thread = threading.Thread(
            target=play_thread,
            args=(on_complete, on_started, stop_evt),
            daemon=True,
        )
        self._play_thread.start()

    def play_sync(
        self,
        sample: Sample,
        on_started: Callable[[], None] | None = None,
    ) -> None:
        """Play a sample (blocking)"""
        done = threading.Event()
        self.play(sample, on_complete=done.set, on_started=on_started)
        thread = self._play_thread
        if thread is not None:
            thread.join()
        else:
            done.wait()

    def stop(self) -> None:
        """Stop playback"""
        if self._playing:
            log.info("Stopping playback")
        self._stop_event.set()
        self._playing = False
        thread = self._play_thread
        self._play_thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self.panic()
        self._current_position = 0.0

    def is_playing(self) -> bool:
        """Check if currently playing"""
        return self._playing

    def get_position(self) -> float:
        """Get current playback position in seconds"""
        return self._current_position


@lru_cache(maxsize=1)
def get_player() -> SamplePlayer:
    """Get the global player instance"""
    return SamplePlayer()
