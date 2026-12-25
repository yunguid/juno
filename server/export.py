"""Export samples to MIDI files for Ableton import"""

import io

import mido

from .models import SOUND_CHANNELS, Sample, note_to_midi


def _resolve_pitch_overlaps(
    spans: list[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    """Truncate overlapping spans on the same MIDI pitch to keep note_on/note_off balanced."""
    if not spans:
        return []

    ordered = sorted(spans, key=lambda span: (span[0], span[1]))
    resolved: list[tuple[int, int, int]] = []

    for start_tick, end_tick, velocity in ordered:
        if not resolved:
            resolved.append((start_tick, end_tick, velocity))
            continue

        prev_start, prev_end, prev_vel = resolved[-1]
        if start_tick == prev_start:
            # Merge duplicate same-pitch triggers at the exact same tick.
            resolved[-1] = (prev_start, max(prev_end, end_tick), max(prev_vel, velocity))
            continue

        if prev_end > start_tick:
            # Truncate the active note right before the next same-pitch attack.
            resolved[-1] = (prev_start, start_tick, prev_vel)

        resolved.append((start_tick, end_tick, velocity))

    return resolved


def sample_to_midi_file(sample: Sample) -> bytes:
    """Convert a Sample to a standard MIDI file (bytes)"""
    mid = mido.MidiFile(type=1)  # Type 1 = multiple tracks

    # Ticks per beat (standard resolution)
    ticks_per_beat = 480
    mid.ticks_per_beat = ticks_per_beat

    # Create tempo track
    tempo_track = mido.MidiTrack()
    mid.tracks.append(tempo_track)

    # Set tempo (microseconds per beat)
    tempo = mido.bpm2tempo(sample.bpm)
    tempo_track.append(mido.MetaMessage("set_tempo", tempo=tempo, time=0))
    tempo_track.append(
        mido.MetaMessage(
            "time_signature",
            numerator=sample.time_signature[0],
            denominator=sample.time_signature[1],
            time=0,
        )
    )
    tempo_track.append(mido.MetaMessage("track_name", name=sample.name, time=0))
    tempo_track.append(mido.MetaMessage("end_of_track", time=0))

    # Create a track for each layer
    for layer in sample.layers:
        if layer.muted:
            continue

        track = mido.MidiTrack()
        mid.tracks.append(track)

        channel = SOUND_CHANNELS[layer.sound]

        # Track metadata and tick-0 channel controls
        track.append(mido.MetaMessage("track_name", name=layer.name, time=0))
        track.append(
            mido.Message(
                "control_change",
                control=7,
                value=layer.volume,
                channel=channel,
                time=0,
            )
        )
        track.append(
            mido.Message(
                "control_change",
                control=65,
                value=127 if layer.portamento else 0,
                channel=channel,
                time=0,
            )
        )
        track.append(
            mido.Message(
                "control_change",
                control=5,
                value=layer.portamento_time,
                channel=channel,
                time=0,
            )
        )

        # Group note spans per MIDI pitch so overlaps can be truncated cleanly
        spans_by_pitch: dict[int, list[tuple[int, int, int]]] = {}

        for note in layer.notes:
            start_ticks = round(note.start * ticks_per_beat)
            duration_ticks = max(1, round(note.duration * ticks_per_beat))
            end_ticks = start_ticks + duration_ticks

            pitches = note.pitch if isinstance(note.pitch, list) else [note.pitch]
            for pitch_name in pitches:
                midi_note = note_to_midi(pitch_name)
                spans_by_pitch.setdefault(midi_note, []).append(
                    (start_ticks, end_ticks, note.velocity)
                )

        # Build balanced note_on / note_off event list
        events: list[dict[str, int | str]] = []
        for midi_note, spans in spans_by_pitch.items():
            for start_ticks, end_ticks, velocity in _resolve_pitch_overlaps(spans):
                events.append(
                    {
                        "type": "note_on",
                        "time": start_ticks,
                        "note": midi_note,
                        "velocity": velocity,
                        "channel": channel,
                    }
                )
                events.append(
                    {
                        "type": "note_off",
                        "time": end_ticks,
                        "note": midi_note,
                        "velocity": 0,
                        "channel": channel,
                    }
                )

        # Sort events by time, strictly ordering note_off before note_on at equal ticks
        events.sort(
            key=lambda e: (
                int(e["time"]),
                0 if e["type"] == "note_off" else 1,
                int(e["note"]),
            )
        )

        # Convert to delta times and add to track
        current_time = 0
        for event in events:
            event_time = int(event["time"])
            delta = event_time - current_time
            current_time = event_time

            if event["type"] == "note_on":
                track.append(
                    mido.Message(
                        "note_on",
                        note=int(event["note"]),
                        velocity=int(event["velocity"]),
                        channel=int(event["channel"]),
                        time=delta,
                    )
                )
            else:
                track.append(
                    mido.Message(
                        "note_off",
                        note=int(event["note"]),
                        velocity=0,
                        channel=int(event["channel"]),
                        time=delta,
                    )
                )

        track.append(mido.MetaMessage("end_of_track", time=0))

    # Write to bytes
    buffer = io.BytesIO()
    mid.save(file=buffer)
    return buffer.getvalue()
