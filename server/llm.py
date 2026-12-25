"""LLM integration for sample generation."""

import json
import re
import time
import uuid
from copy import copy

from pydantic import ValidationError

from .llm_providers import LLMConfig, complete, get_config
from .logger import get_logger
from .models import Layer, Note, Sample, SoundType
from .prompts import (
    get_random_chord_example,
    get_random_melody_example,
    get_system_prompt,
)

log = get_logger("llm")


# --- Prompts ---

SYSTEM_PROMPT = """You are a music production AI that creates MIDI samples for a Yamaha synthesizer.
You output structured JSON that defines musical layers.

You have 3 sounds available:
- bass: Deep, sub-heavy bass sounds. Use octaves 1-3 (e.g., C1, E2, G2)
- pad: Lush, atmospheric pad sounds. Use octaves 3-5 (e.g., C4, E4, G4). Great for chords.
- lead: Melodic lead sounds. Use octaves 4-6 (e.g., C5, E5, G5). Great for melodies.

Musical guidelines:
- Keep everything in the same key for harmonic coherence
- Bass notes should be simple, rhythmic, and lock with the groove
- Pads provide harmonic foundation - use sustained chords
- Lead melodies should be memorable and complement the harmony
- Use velocity variation (60-127) for dynamics
- Think about note spacing and rhythm

Output ONLY valid JSON matching this exact structure:
{
  "name": "sample name",
  "bpm": 85,
  "bars": 4,
  "key": "C minor",
  "layers": [
    {
      "id": "unique-id",
      "name": "layer description",
      "sound": "bass|pad|lead",
      "notes": [
        {"pitch": "C2", "start": 0, "duration": 0.5, "velocity": 100},
        {"pitch": ["C4", "Eb4", "G4"], "start": 0, "duration": 4, "velocity": 70}
      ]
    }
  ]
}

Where:
- start: beat number (0 = first beat, 1 = second beat, etc.)
- duration: length in beats
- pitch: single note "C4" or chord ["C4", "E4", "G4"]
- velocity: 1-127 (loudness)

Be creative but musically coherent. Make it sound good!"""


IMPROVE_SYSTEM_PROMPT = """You are a music production AI. Improve musical layers based on user feedback.

Output ONLY valid JSON - no markdown, no explanation, no extra text.

Format:
{"layers": [{"id": "xxx", "name": "description", "sound": "pad", "notes": [{"pitch": "C4", "start": 0, "duration": 2, "velocity": 80}]}]}

LAYER-SPECIFIC IMPROVEMENT RULES:

PAD (chords):
- Use 4-6 note spread voicings
- pitch MUST be an array: ["C3", "G3", "Bb4", "D5", "Eb5"]
- Velocity: 55-75 (sit back in mix)
- Duration: 2-4 beats per chord
- Focus on voice leading and emotional progressions

LEAD (melody):
- pitch is a single string: "G5"
- Velocity: 55-90 (varied, not too loud)
- Mix note durations: 0.25, 0.5, 1, 2 beats
- Include syncopation and space
- Create melodic contour (rise and fall)

BASS:
- pitch is a single string: "C2"
- Velocity: 75-85 (consistent)
- Duration: mostly 2-4 beats (simple)
- Follow chord roots

Important:
- Keep the exact same layer IDs from the input
- Only include layers that have feedback
- Make the requested changes while keeping musicality and harmonic coherence with untouched layers"""


# Ordered by specificity so sub-genres match before broad mood terms.
_GENRE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("synthwave", ("synthwave", "retrowave", "outrun", "vaporwave", "80s")),
    ("rnb", ("rnb", "r&b", "neo-soul", "soul", "frank ocean", "sza", "daniel caesar")),
    ("jazz", ("jazz", "bebop", "swing", "bill evans", "coltrane", "miles")),
    ("blues", ("blues", "12-bar", "twelve-bar", "delta blues", "shuffle")),
    ("funk", ("funk", "funky", "vulfpeck", "james brown", "parliament", "boogie")),
    ("lofi", ("lofi", "lo-fi", "chill", "study", "relax")),
    ("gospel", ("gospel", "church", "uplifting", "spiritual")),
    ("indie", ("indie", "alternative", "dream pop", "shoegaze", "bedroom pop")),
    ("trap", ("trap", "hip-hop", "hip hop", "rap", "808")),
    ("electronic", ("edm", "electronic", "house", "techno", "dance")),
    ("cinematic", ("classical", "orchestral", "cinematic", "film", "epic")),
    ("pop", ("pop", "catchy", "radio", "mainstream")),
    ("ambient", ("ambient", "atmospheric", "ethereal", "vangelis", "blade runner", "space")),
    ("dark", ("dark", "moody", "intense", "weeknd", "tense", "dramatic")),
]

_GENRE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        genre,
        re.compile(
            r"\b(?:" + "|".join(re.escape(kw) for kw in keywords) + r")\b",
            re.IGNORECASE,
        ),
    )
    for genre, keywords in _GENRE_KEYWORDS
]


# --- Utilities ---


def extract_json(text: str) -> str:
    """Extract JSON from an LLM response, handling fences and surrounding prose."""
    stripped = text.strip()

    fence_match = re.search(
        r"```(?:json)?\s*\n?(.*?)```",
        stripped,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if fence_match:
        return fence_match.group(1).strip()

    open_fence = re.search(
        r"```(?:json)?\s*\n?(.*)",
        stripped,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if open_fence:
        return open_fence.group(1).strip()

    start = stripped.find("{")
    if start == -1:
        return stripped

    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(stripped)):
        ch = stripped[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return stripped[start : idx + 1]

    # Truncated JSON object after leading prose: return from opening brace for repair
    return stripped[start:]


def _close_json_stack(candidate: str) -> str:
    """Close any open string, brackets, and braces in LIFO order."""
    s = candidate.rstrip()
    stack: list[str] = []
    in_string = False
    escape = False

    for ch in s:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]") and stack and stack[-1] == ch:
                stack.pop()

    if in_string:
        if escape:
            s = s[:-1]
        s += '"'

    s = s.rstrip()
    while s.endswith(","):
        s = s[:-1].rstrip()

    if stack:
        s += "".join(reversed(stack))

    return s


def _find_safe_cut_positions(text: str) -> list[int]:
    """Find indices right before trailing incomplete tokens outside strings."""
    positions: list[int] = []
    in_string = False
    escape = False

    for idx, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == ",":
                positions.append(idx)
            elif ch in ("{", "["):
                positions.append(idx + 1)

    return positions


def repair_truncated_json(json_str: str) -> str:
    """Repair truncated JSON using a stack-based closer that respects strings and escapes."""
    trimmed = json_str.strip()
    if not trimmed:
        return trimmed

    direct = _close_json_stack(trimmed)
    try:
        json.loads(direct)
    except json.JSONDecodeError:
        pass
    else:
        return direct

    # If truncation happened mid-key, after a colon, or mid-literal, backtrack to the
    # last structural boundary outside strings and close the remaining stack.
    for cut in reversed(_find_safe_cut_positions(trimmed)):
        candidate = _close_json_stack(trimmed[:cut])
        try:
            json.loads(candidate)
        except json.JSONDecodeError:
            continue
        return candidate

    return direct


def _parse_json_response(content: str) -> dict:
    """Extract, parse, and if needed repair a JSON object from an LLM response."""
    json_str = extract_json(content)
    try:
        data = json.loads(json_str)
    except json.JSONDecodeError as exc:
        log.warning(f"JSON parse error: {exc}, attempting repair...")
        log.debug(f"Original JSON: {json_str[:500]}...")
        repaired = repair_truncated_json(json_str)
        try:
            data = json.loads(repaired)
            log.info("JSON repair successful")
        except json.JSONDecodeError as exc2:
            log.error(f"JSON repair failed: {exc2}")
            log.error(f"JSON was: {json_str[:1000]}")
            raise ValueError(f"Failed to parse LLM response: {exc2}") from exc2

    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from LLM, got {type(data).__name__}")
    return data


def parse_notes(notes_data: list[dict]) -> list[Note]:
    """Parse note data from JSON into validated Note objects."""
    return [
        Note(
            pitch=n["pitch"],
            start=n["start"],
            duration=n["duration"],
            velocity=n.get("velocity", 80),
        )
        for n in notes_data
    ]


def parse_layer(data: dict, sound_override: SoundType | None = None) -> Layer:
    """Parse layer data from JSON into a validated Layer object."""
    sound = sound_override or SoundType(data["sound"])
    use_portamento = sound == SoundType.LEAD

    return Layer(
        id=data.get("id") or str(uuid.uuid4())[:8],
        name=data.get("name") or f"{sound.value} layer",
        sound=sound,
        notes=parse_notes(data.get("notes", [])),
        portamento=use_portamento,
        portamento_time=50 if use_portamento else 0,
    )


def _format_layer_summary(layer: Layer) -> str:
    """Format a compact timing and pitch summary for a layer."""
    notes = layer.notes if layer.sound == SoundType.PAD else layer.notes[:24]
    timings = [f"{n.start:g}" for n in notes]
    pitches = [
        n.pitch if isinstance(n.pitch, str) else "+".join(n.pitch)
        for n in notes
    ]
    suffix = "..." if len(layer.notes) > len(notes) else ""
    return (
        f"- {layer.sound.value}: notes at beats [{', '.join(timings)}{suffix}], "
        f"pitches: {', '.join(pitches)}{suffix}\n"
    )


def build_layer_context(
    existing_layers: list[Layer],
    target_sound: SoundType | None = None,
) -> str:
    """Build context string from existing layers tailored to the target layer role."""
    if not existing_layers:
        return ""

    if target_sound == SoundType.BASS:
        context = (
            "\n\nEXISTING LAYERS - lock harmonically with the chord changes "
            "and support the rhythm:\n"
        )
        for layer in existing_layers:
            context += _format_layer_summary(layer)
        context += (
            "\nAnchor the chord roots on the harmonic changes and keep the low end steady.\n"
        )
        return context

    context = "\n\nEXISTING LAYERS - create COUNTERPOINT, don't copy their rhythm:\n"
    for layer in existing_layers:
        context += _format_layer_summary(layer)
    context += "\nPlay BETWEEN their notes, not ON them. Create rhythmic contrast!\n"
    return context


# --- Genre Detection and Layer Prompts ---


def _detect_genre(prompt: str) -> str:
    """Detect genre/vibe from user prompt using word-boundary matching."""
    for genre, pattern in _GENRE_PATTERNS:
        if pattern.search(prompt):
            return genre
    return "emotional"


def _climax_guidance(bars: int) -> str:
    """Build bar-count-aware phrasing guidance for lead melodies."""
    if bars <= 1:
        return "Build a concise melodic arc that peaks in the second half of bar 1."
    if bars == 2:
        return "Establish the motif in bar 1 and resolve in bar 2."
    climax_bar = max(2, min(bars - 1, round(bars * 0.75)))
    return f"Peak energy around bar {climax_bar} of {bars}, then resolve."


def _extract_pitch_class(note_name: str) -> str:
    """Extract note letter and accidental from a pitch name (e.g., 'Eb3' -> 'Eb')."""
    return "".join(ch for ch in note_name if not ch.isdigit() and ch != "-")


def _get_layer_specific_prompt(
    sound_type: SoundType,
    prompt: str,
    key: str,
    bpm: int,
    bars: int,
    existing_layers: list[Layer] | None,
) -> str:
    """Build a specialized prompt for each layer type with genre and tempo awareness."""
    beats = bars * 4
    genre = _detect_genre(prompt)

    if sound_type == SoundType.PAD:
        chord_example = get_random_chord_example(genre)

        return (
            f"{genre.upper()} chord progression. Key: {key}. Tempo: {bpm} BPM. "
            f"{bars} bars ({beats} beats).\n"
            f"Vibe: {prompt}\n\n"
            f"INSPIRATION (transpose to {key}, don't copy):\n"
            f"{chord_example}\n\n"
            f"Output {bars} bars of chords. Use 4-6 note voicings. Velocity 55-70."
        )

    if sound_type == SoundType.LEAD:
        melody_example = get_random_melody_example(genre)

        chord_info = ""
        if existing_layers:
            pad_layer = next((layer for layer in existing_layers if layer.sound == SoundType.PAD), None)
            if pad_layer:
                chord_tones = []
                for note in pad_layer.notes:
                    if isinstance(note.pitch, list) and len(note.pitch) > 1:
                        chord_tones.append(f"beat {note.start:g}: {note.pitch[1:3]}")
                if chord_tones:
                    chord_info = "Hit these chord tones: " + ", ".join(chord_tones)

        climax_line = _climax_guidance(bars)
        return (
            f"{genre.upper()} melody. Key: {key}. Tempo: {bpm} BPM. "
            f"{bars} bars ({beats} beats).\n"
            f"Vibe: {prompt}\n\n"
            "INSPIRATION (adapt rhythm to your melody):\n"
            f"{melody_example}\n\n"
            f"{chord_info}\n\n"
            "Output melody with VARIED rhythms (0.25, 0.5, 1, 2 beats). "
            "Use SYNCOPATION (0.5, 1.5, 2.5).\n"
            f"Leave SPACE. {climax_line} Velocity 55-85."
        )

    # BASS
    root_sequence = ""
    if existing_layers:
        pad_layer = next((layer for layer in existing_layers if layer.sound == SoundType.PAD), None)
        if pad_layer:
            roots = []
            for note in pad_layer.notes:
                if isinstance(note.pitch, list) and note.pitch:
                    note_name = _extract_pitch_class(note.pitch[0])
                    roots.append(f"{note_name}2 at beat {note.start:g}")
                elif isinstance(note.pitch, str):
                    note_name = _extract_pitch_class(note.pitch)
                    roots.append(f"{note_name}2 at beat {note.start:g}")
            if roots:
                root_sequence = "Play these roots: " + ", ".join(roots)

    if bpm < 80:
        rhythm_hint = "Simple sustained whole notes (4 beats) per chord change."
    elif bpm <= 110:
        rhythm_hint = "Simple whole or half notes (2-4 beats) locked to the chord changes."
    else:
        rhythm_hint = "Steady half or quarter notes locked to the groove and chord changes."

    return (
        f"{genre.upper()} bass line. Key: {key}. Tempo: {bpm} BPM. "
        f"{bars} bars ({beats} beats).\n"
        f"Vibe: {prompt}\n\n"
        f"{root_sequence if root_sequence else 'Play root notes matching the chord changes.'}\n\n"
        f"{rhythm_hint} Octave 1-2. Velocity 75-85."
    )


# --- Main Functions ---


def generate_single_layer(
    sound_type: SoundType,
    prompt: str,
    key: str,
    bpm: int,
    bars: int,
    existing_layers: list[Layer] | None = None,
    config: LLMConfig | None = None,
) -> Layer:
    """Generate a single layer with context of existing layers."""
    log.info(f"Generating {sound_type.value} layer...")
    start_time = time.time()

    system = get_system_prompt(sound_type.value)
    if not system:
        raise ValueError(f"Unknown sound type: {sound_type}")

    user_prompt = _get_layer_specific_prompt(
        sound_type, prompt, key, bpm, bars, existing_layers
    )

    if existing_layers:
        user_prompt += build_layer_context(existing_layers, target_sound=sound_type)

    log.debug(f"System prompt ({len(system)} chars)")
    log.debug(f"User prompt: {user_prompt[:200]}...")

    cfg = config or get_config()
    response = complete(system, user_prompt, cfg)

    elapsed = time.time() - start_time
    log.info(f"LLM responded in {elapsed:.1f}s (model: {response.model})")

    try:
        data = _parse_json_response(response.content)
        layer_data = data if "notes" in data else data.get("layers", [{}])[0]
        layer = parse_layer(layer_data, sound_override=sound_type)
        log.info(f"{sound_type.value} layer generated ({len(layer.notes)} notes)")
        return layer
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
        log.error(f"Failed to parse layer response: {exc}")
        log.error(f"Response was: {response.content[:500]}")
        raise ValueError(f"Failed to generate {sound_type.value} layer: {exc}") from exc


def generate_sample(
    prompt: str,
    bpm: int | None = None,
    bars: int | None = None,
    config: LLMConfig | None = None,
) -> Sample:
    """Generate a full sample from a text prompt."""
    log.info("Generating full sample...")
    start_time = time.time()

    user_prompt = prompt
    if bpm:
        user_prompt += f"\nBPM: {bpm}"
    if bars:
        user_prompt += f"\nLength: {bars} bars"

    cfg = config or get_config()
    response = complete(SYSTEM_PROMPT, user_prompt, cfg)

    elapsed = time.time() - start_time
    log.info(f"LLM responded in {elapsed:.1f}s (model: {response.model})")

    try:
        data = _parse_json_response(response.content)
        layers = [parse_layer(ld) for ld in data.get("layers", [])]
        return Sample(
            id=str(uuid.uuid4())[:8],
            name=data.get("name") or "Generated Sample",
            prompt=prompt,
            key=data.get("key") or "C minor",
            bpm=data.get("bpm", bpm or 90),
            bars=data.get("bars", bars or 4),
            layers=layers,
        )
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
        log.error(f"Failed to parse generated sample: {exc}")
        log.error(f"Response was: {response.content[:500]}")
        raise ValueError(f"Failed to generate sample: {exc}") from exc


def edit_layer(
    sample: Sample,
    layer_id: str,
    prompt: str,
    config: LLMConfig | None = None,
) -> Sample:
    """Edit a specific layer based on a prompt."""
    layer = next((item for item in sample.layers if item.id == layer_id), None)
    if not layer:
        raise ValueError(f"Layer {layer_id} not found")

    other_layers = [item for item in sample.layers if item.id != layer_id]
    context = {
        "prompt": sample.prompt,
        "key": sample.key,
        "bpm": sample.bpm,
        "bars": sample.bars,
        "current_layer": layer.model_dump(),
        "other_layers": [item.model_dump() for item in other_layers],
    }

    user_prompt = f"""The user wants to edit the "{layer.name}" layer.

Current sample context:
{json.dumps(context, indent=2)}

User request: {prompt}

Output ONLY the updated layer JSON (just the single layer, not the full sample):
{{"id": "{layer_id}", "name": "...", "sound": "{layer.sound.value}", "notes": [...]}}"""

    cfg = config or get_config()
    response = complete(SYSTEM_PROMPT, user_prompt, cfg)

    try:
        layer_data = _parse_json_response(response.content)
        updated_layer = parse_layer(layer_data, sound_override=layer.sound).model_copy(
            update={
                "id": layer_id,
                "muted": layer.muted,
                "volume": layer.volume,
                "patch_id": layer.patch_id,
                "patch_name": layer.patch_name,
            }
        )
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
        log.error(f"Failed to parse edited layer response: {exc}")
        log.error(f"Response was: {response.content[:500]}")
        raise ValueError(f"Failed to edit layer {layer_id}: {exc}") from exc

    new_layers = [updated_layer if item.id == layer_id else item for item in sample.layers]
    return sample.model_copy(update={"layers": new_layers})


def add_layer(
    sample: Sample,
    prompt: str,
    sound: SoundType,
    config: LLMConfig | None = None,
) -> Sample:
    """Add a new layer to the sample."""
    context = {
        "prompt": sample.prompt,
        "key": sample.key,
        "bpm": sample.bpm,
        "bars": sample.bars,
        "existing_layers": [item.model_dump() for item in sample.layers],
    }

    user_prompt = f"""Add a new {sound.value} layer to this sample.

Current sample context:
{json.dumps(context, indent=2)}

User request: {prompt}

The new layer should complement the existing layers. Output ONLY the new layer JSON:
{{"id": "new-id", "name": "...", "sound": "{sound.value}", "notes": [...]}}"""

    cfg = config or get_config()
    response = complete(SYSTEM_PROMPT, user_prompt, cfg)

    try:
        layer_data = _parse_json_response(response.content)
        new_layer = parse_layer(layer_data, sound_override=sound)
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
        log.error(f"Failed to parse added layer response: {exc}")
        log.error(f"Response was: {response.content[:500]}")
        raise ValueError(f"Failed to add {sound.value} layer: {exc}") from exc

    return sample.model_copy(update={"layers": [*sample.layers, new_layer]})


def improve_layers(
    sample: Sample,
    feedback: dict[str, str],
    config: LLMConfig | None = None,
) -> Sample:
    """Improve layers based on user feedback while preserving full musical context."""
    log.info("Improving layers based on feedback...")
    start_time = time.time()

    layers_context: list[dict] = []
    untouched_context: list[dict] = []
    for layer in sample.layers:
        layer_feedback = feedback.get(layer.sound.value, "").strip()
        if layer_feedback:
            layers_context.append(
                {
                    "id": layer.id,
                    "sound": layer.sound.value,
                    "name": layer.name,
                    "notes": [note.model_dump() for note in layer.notes],
                    "feedback": layer_feedback,
                }
            )
        else:
            untouched_context.append(
                {
                    "id": layer.id,
                    "sound": layer.sound.value,
                    "name": layer.name,
                    "notes": [
                        {
                            "pitch": note.pitch,
                            "start": note.start,
                            "duration": note.duration,
                        }
                        for note in layer.notes
                    ],
                }
            )

    if not layers_context:
        log.info("No feedback provided, returning original sample")
        return sample

    prompt_line = f"Original prompt: {sample.prompt}\n" if sample.prompt else ""
    untouched_section = ""
    if untouched_context:
        untouched_section = (
            "\nUntouched layers (keep harmony and rhythm aligned with these; do NOT output them):\n"
            f"{json.dumps(untouched_context, indent=2)}\n"
        )

    user_prompt = (
        f"{prompt_line}"
        f"Key: {sample.key}, BPM: {sample.bpm}, Bars: {sample.bars}\n"
        f"{untouched_section}\n"
        "Layers to improve (current notes and user feedback):\n"
        f"{json.dumps(layers_context, indent=2)}\n\n"
        "Generate improved layers based on feedback. Keep it musical and coherent."
    )

    improve_config = copy(config or get_config())
    improve_config.max_tokens = max(improve_config.max_tokens, 4096)

    response = complete(IMPROVE_SYSTEM_PROMPT, user_prompt, improve_config)

    elapsed = time.time() - start_time
    log.info(f"LLM responded in {elapsed:.1f}s (model: {response.model})")

    try:
        data = _parse_json_response(response.content)
        improved_layers = {
            ld["id"]: ld
            for ld in data.get("layers", [])
            if isinstance(ld, dict) and "id" in ld
        }

        new_layers: list[Layer] = []
        for layer in sample.layers:
            if layer.id in improved_layers:
                improved_data = improved_layers[layer.id]
                new_layer = parse_layer(improved_data, sound_override=layer.sound).model_copy(
                    update={
                        "id": layer.id,
                        "muted": layer.muted,
                        "volume": layer.volume,
                        "patch_id": layer.patch_id,
                        "patch_name": layer.patch_name,
                    }
                )
                new_layers.append(new_layer)
                log.info(f"Improved {layer.sound.value}: '{new_layer.name}'")
            else:
                new_layers.append(layer)
                log.info(f"Kept {layer.sound.value} unchanged")
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValidationError, ValueError) as exc:
        log.error(f"Failed to parse improved layers response: {exc}")
        log.error(f"Response was: {response.content[:500]}")
        raise ValueError(f"Failed to improve layers: {exc}") from exc

    return sample.model_copy(update={"layers": new_layers})
