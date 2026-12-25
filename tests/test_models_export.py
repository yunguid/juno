"""Tests for server.models and server.export."""
from __future__ import annotations

import io

import mido
import pytest
from pydantic import ValidationError

from server.export import sample_to_midi_file
from server.models import (
    GenerateRequest,
    Layer,
    Note,
    Patch,
    Sample,
    SoundType,
    StartSessionRequest,
    note_to_midi,
)


def test_note_to_midi_enharmonics_and_double_accidentals() -> None:
    assert note_to_midi("C4") == 60
    assert note_to_midi("Db4") == 61
    assert note_to_midi("Cb4") == 59
    assert note_to_midi("B#3") == 60
    assert note_to_midi("Cbb4") == 58
    # Regression test: Dbb4 is C4 (60), not C3 (48)
    assert note_to_midi("Dbb4") == 60
    assert note_to_midi("E##4") == 66
    assert note_to_midi(" c4 ") == 60
    assert note_to_midi("bb3") == 58
    assert note_to_midi("f#4") == 66


def test_note_to_midi_rejects_invalid_notes() -> None:
    with pytest.raises(ValueError, match="Invalid note name"):
        note_to_midi("H4")
    with pytest.raises(ValueError, match="Invalid note name"):
        note_to_midi("C10")


def test_note_and_request_validation() -> None:
    note = Note(pitch=" c#4 ", start=0.0, duration=1.5, velocity=90)
    assert note.pitch == "C#4"

    chord = Note(pitch=["d3", " f3 ", "a3"], start=1.0, duration=2.0)
    assert chord.pitch == ["D3", "F3", "A3"]

    with pytest.raises(ValidationError):
        Note(pitch="Z9", start=0.0, duration=1.0)
    with pytest.raises(ValidationError):
        Note(pitch=[], start=0.0, duration=1.0)
    with pytest.raises(ValidationError):
        Note(pitch="C4", start=-0.5, duration=1.0)
    with pytest.raises(ValidationError):
        Note(pitch="C4", start=0.0, duration=0.0)

    with pytest.raises(ValidationError):
        Patch(id="p1", name="Test", category="Pad", bank_msb=128, bank_lsb=0, program=0)

    with pytest.raises(ValidationError):
        StartSessionRequest(prompt="   ", bpm=90, bars=4)
    with pytest.raises(ValidationError):
        StartSessionRequest(prompt="Ambient pad", bpm=300, bars=4)
    with pytest.raises(ValidationError):
        GenerateRequest(prompt="Ambient pad", bars=64)

    with pytest.raises(ValidationError):
        Sample(id="s1", name="Bad TS", time_signature=(4, 3), layers=[])


def test_midi_export_emits_ccs_rounds_ticks_and_balances_overlaps() -> None:
    sample = Sample(
        id="exp-1",
        name="Export Fidelity Test",
        key="D minor",
        bpm=120,
        bars=2,
        layers=[
            Layer(
                id="pad-1",
                name="Warm Pad",
                sound=SoundType.PAD,
                volume=88,
                portamento=True,
                portamento_time=55,
                notes=[
                    # Fractional triplet start + overlapping identical pitch C4
                    Note(pitch=["C4", "E4"], start=0.0, duration=2.0, velocity=75),
                    Note(pitch="C4", start=1.0 / 3.0, duration=1.0, velocity=82),
                ],
            ),
            Layer(
                id="muted-1",
                name="Muted Bass",
                sound=SoundType.BASS,
                muted=True,
                notes=[Note(pitch="C2", start=0.0, duration=4.0, velocity=90)],
            ),
        ],
    )

    midi_bytes = sample_to_midi_file(sample)
    mid = mido.MidiFile(file=io.BytesIO(midi_bytes))
    assert mid.type == 1
    assert len(mid.tracks) == 2  # tempo track + 1 unmuted layer track

    pad_track = mid.tracks[1]
    ccs = {(m.control, m.value) for m in pad_track if m.type == "control_change"}
    assert (7, 88) in ccs
    assert (65, 127) in ccs
    assert (5, 55) in ccs

    note_ons = [m for m in pad_track if m.type == "note_on" and m.velocity > 0]
    note_offs = [m for m in pad_track if m.type == "note_off"]
    assert len(note_ons) == len(note_offs) == 3

    # Verify C4 is never double-active simultaneously (overlap resolved cleanly)
    active: set[int] = set()
    for msg in pad_track:
        if msg.type == "note_on" and msg.velocity > 0:
            assert msg.note not in active
            active.add(msg.note)
        elif msg.type == "note_off":
            active.discard(msg.note)
    assert active == set()
