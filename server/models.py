"""Sample schema and data models for Juno"""

from enum import StrEnum

from pydantic import BaseModel, Field, field_validator


class Patch(BaseModel):
    """A synth patch/preset on the MONTAGE M"""

    id: str  # Unique identifier (e.g., "preset-063-000-001")
    name: str  # Display name (e.g., "Warm Pad")
    category: str  # Category (e.g., "Pad", "Synth Lead", "Synth Bass")
    sub_category: str | None = None  # Sub-category (e.g., "Acoustic")
    bank_msb: int = Field(ge=0, le=127)  # Bank Select MSB (0-127)
    bank_lsb: int = Field(ge=0, le=127)  # Bank Select LSB (0-127)
    program: int = Field(ge=0, le=127)  # Program Change number (0-127)
    tags: list[str] = Field(default_factory=list)  # Search tags


class PatchCategory(BaseModel):
    """Category for organizing patches"""

    id: str
    name: str
    count: int = 0


class SoundType(StrEnum):
    BASS = "bass"
    PAD = "pad"
    LEAD = "lead"


# MIDI channel mapping for each sound type
SOUND_CHANNELS = {
    SoundType.BASS: 0,  # Channel 1
    SoundType.PAD: 1,  # Channel 2
    SoundType.LEAD: 2,  # Channel 3
}


# Note name to MIDI number conversion
NOTE_TO_MIDI: dict[str, int] = {}
for _octave in range(-1, 10):
    for _i, _note in enumerate(
        ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    ):
        _midi_num = (_octave + 1) * 12 + _i
        if 0 <= _midi_num <= 127:
            NOTE_TO_MIDI[f"{_note}{_octave}"] = _midi_num
            _flat_map = {"C#": "Db", "D#": "Eb", "F#": "Gb", "G#": "Ab", "A#": "Bb"}
            if _note in _flat_map:
                NOTE_TO_MIDI[f"{_flat_map[_note]}{_octave}"] = _midi_num

# Add enharmonic equivalents that the LLM might generate
# Cb = B (one octave lower), Fb = E, B# = C (next octave), E# = F
for _octave in range(-1, 10):
    _b_midi = NOTE_TO_MIDI.get(f"B{_octave - 1}")
    if _b_midi is not None:
        NOTE_TO_MIDI[f"Cb{_octave}"] = _b_midi
    _e_midi = NOTE_TO_MIDI.get(f"E{_octave}")
    if _e_midi is not None:
        NOTE_TO_MIDI[f"Fb{_octave}"] = _e_midi
    _c_midi = NOTE_TO_MIDI.get(f"C{_octave + 1}")
    if _c_midi is not None:
        NOTE_TO_MIDI[f"B#{_octave}"] = _c_midi
    _f_midi = NOTE_TO_MIDI.get(f"F{_octave}")
    if _f_midi is not None:
        NOTE_TO_MIDI[f"E#{_octave}"] = _f_midi

# Add double-flats and double-sharps (LLM sometimes generates these)
# Double-flat (bb) lowers by 2 semitones, double-sharp (##) raises by 2
DOUBLE_FLAT_MAP = {
    "Cbb": "Bb",
    "Dbb": "C",
    "Ebb": "D",
    "Fbb": "Eb",
    "Gbb": "F",
    "Abb": "G",
    "Bbb": "A",
}
DOUBLE_SHARP_MAP = {
    "C##": "D",
    "D##": "E",
    "E##": "F#",
    "F##": "G",
    "G##": "A",
    "A##": "B",
    "B##": "C#",
}
for _octave in range(-1, 10):
    for _dbl_flat, _equiv in DOUBLE_FLAT_MAP.items():
        # Only Cbb wraps into the previous octave (e.g., Cbb4 -> Bb3, Dbb4 -> C4)
        _target_oct = _octave - 1 if _dbl_flat == "Cbb" else _octave
        _target_midi = NOTE_TO_MIDI.get(f"{_equiv}{_target_oct}")
        if _target_midi is not None:
            NOTE_TO_MIDI[f"{_dbl_flat}{_octave}"] = _target_midi
    for _dbl_sharp, _equiv in DOUBLE_SHARP_MAP.items():
        # Only B## wraps into the next octave (e.g., B##4 -> C#5)
        _target_oct = _octave + 1 if _dbl_sharp == "B##" else _octave
        _target_midi = NOTE_TO_MIDI.get(f"{_equiv}{_target_oct}")
        if _target_midi is not None:
            NOTE_TO_MIDI[f"{_dbl_sharp}{_octave}"] = _target_midi


def _normalize_note_name(note_name: str) -> str:
    """Strip whitespace and normalize note letter/accidental casing."""
    cleaned = note_name.strip()
    if not cleaned:
        raise ValueError(f"Invalid note name: {note_name}")
    return cleaned[0].upper() + cleaned[1:].lower()


def note_to_midi(note_name: str) -> int:
    """Convert note name (e.g., 'C4') to MIDI number (e.g., 60)"""
    normalized = _normalize_note_name(note_name)
    if normalized not in NOTE_TO_MIDI:
        raise ValueError(f"Invalid note name: {note_name}")
    return NOTE_TO_MIDI[normalized]


class Note(BaseModel):
    """A single note or chord in a layer"""

    pitch: str | list[str]  # "C4" or ["C4", "E4", "G4"] for chords
    start: float = Field(ge=0.0, allow_inf_nan=False)  # Start time in beats (0 = beginning)
    duration: float = Field(gt=0.0, allow_inf_nan=False)  # Duration in beats
    velocity: int = Field(default=80, ge=1, le=127)

    @field_validator("pitch")
    @classmethod
    def validate_pitch(cls, value: str | list[str]) -> str | list[str]:
        if isinstance(value, str):
            normalized = _normalize_note_name(value)
            note_to_midi(normalized)
            return normalized

        if not value:
            raise ValueError("Pitch list must not be empty")

        normalized_list: list[str] = []
        for pitch_item in value:
            normalized = _normalize_note_name(pitch_item)
            note_to_midi(normalized)
            normalized_list.append(normalized)
        return normalized_list


class Layer(BaseModel):
    """A single layer/track in the sample"""

    id: str  # Unique identifier
    name: str  # Display name (e.g., "dreamy pad")
    sound: SoundType  # Which sound to use
    notes: list[Note]  # The notes in this layer
    muted: bool = False  # Whether layer is muted
    volume: int = Field(default=100, ge=0, le=127)  # Layer volume (CC7)
    portamento: bool = False  # Enable glide between notes (CC65)
    portamento_time: int = Field(default=40, ge=0, le=127)  # Glide speed (CC5)
    patch_id: str | None = None  # Reference to selected patch
    patch_name: str | None = None  # Cached patch name for display


class Sample(BaseModel):
    """Complete sample definition"""

    id: str  # Unique identifier
    name: str  # User-facing name
    prompt: str = ""  # Original user prompt
    key: str = "C minor"  # Musical key
    bpm: int = Field(default=90, ge=40, le=200)
    time_signature: tuple[int, int] = (4, 4)
    bars: int = Field(default=4, ge=1, le=32)
    layers: list[Layer]

    @field_validator("time_signature")
    @classmethod
    def validate_time_signature(cls, value: tuple[int, int]) -> tuple[int, int]:
        num, den = value
        if not (1 <= num <= 16):
            raise ValueError(f"Time signature numerator must be 1..16, got {num}")
        if den not in {1, 2, 4, 8, 16}:
            raise ValueError(
                f"Time signature denominator must be one of 1, 2, 4, 8, 16, got {den}"
            )
        return (num, den)

    @property
    def duration_beats(self) -> float:
        """Total duration in beats"""
        return self.bars * self.time_signature[0]

    @property
    def duration_seconds(self) -> float:
        """Total duration in seconds"""
        return self.duration_beats * (60 / self.bpm)


class GenerateRequest(BaseModel):
    """Request to generate a new sample"""

    prompt: str
    bpm: int | None = Field(default=None, ge=40, le=200)
    bars: int | None = Field(default=None, ge=1, le=32)

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Prompt must not be empty")
        return cleaned


class StartSessionRequest(BaseModel):
    """Request to start a new step-by-step session"""

    prompt: str
    key: str = "C minor"
    bpm: int = Field(default=90, ge=40, le=200)
    bars: int = Field(default=4, ge=1, le=32)

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Prompt must not be empty")
        return cleaned


class GenerateLayerRequest(BaseModel):
    """Request to generate a specific layer"""

    sound: SoundType


class LayerEditRequest(BaseModel):
    """Request to edit a specific layer"""

    sample_id: str
    layer_id: str
    prompt: str  # e.g., "make it more melodic" or "add some variation"


class AddLayerRequest(BaseModel):
    """Request to add a new layer to existing sample"""

    sample_id: str
    prompt: str
    sound: SoundType


class SelectPatchRequest(BaseModel):
    """Request to select a patch for a channel"""

    patch_id: str


class SaveToLibraryRequest(BaseModel):
    """Request to save current sample to library"""

    device_id: str


class LibrarySample(BaseModel):
    """A sample stored in the library"""

    id: str
    name: str
    prompt: str | None = None
    key: str | None = None
    bpm: int | None = None
    bars: int | None = None
    duration_seconds: float | None = None
    audio_url: str
    layers: list[dict] | None = None
    created_at: str


class LibraryListResponse(BaseModel):
    """Response for listing library samples"""

    samples: list[LibrarySample]
    total: int


class SaveToLibraryResponse(BaseModel):
    """Response after saving to library"""

    id: str
    audio_url: str
    created_at: str
