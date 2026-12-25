"""Tests for server.patches and server.prompts.loader."""
from __future__ import annotations

from server.patches import get_categories, get_default_patch_id, get_patch_by_id, get_patches
from server.prompts.loader import (
    get_chord_examples,
    get_melody_examples,
    get_system_prompt,
)


def test_patch_categories_report_accurate_counts() -> None:
    categories = {cat.name: cat for cat in get_categories()}
    assert categories["Pad/Choir"].count == 425
    assert categories["Drum / Perc"].count == 206
    assert sum(cat.count for cat in categories.values()) == 3487


def test_patch_lookup_defaults_and_pagination_clamping() -> None:
    pad_default_id = get_default_patch_id("pad")
    assert pad_default_id is not None
    patch = get_patch_by_id(pad_default_id)
    assert patch is not None
    assert patch.id == pad_default_id

    # Piano is included in pad/lead recommendations
    piano_pads, piano_total = get_patches(sound_type="pad", category="Piano", limit=5)
    assert piano_total > 0
    assert len(piano_pads) > 0

    # Category filtering accepts both category name and category id
    by_id, total_by_id = get_patches(category="pad-choir", limit=10)
    by_name, total_by_name = get_patches(category="Pad/Choir", limit=10)
    assert total_by_id == total_by_name == 425
    assert len(by_id) == len(by_name) == 10

    # Negative offset and oversized limit clamp safely
    clamped, _ = get_patches(offset=-50, limit=9999)
    assert len(clamped) <= 500


def test_prompt_loader_strips_headers_and_caches_system_prompts() -> None:
    for genre in ("rnb", "jazz", "blues", "funk", "indie", "synthwave", "emotional"):
        examples = get_chord_examples(genre)
        assert len(examples) > 0
        assert not examples[0].lstrip().startswith("#")

    for genre in ("rnb", "jazz", "emotional", "cinematic"):
        melodies = get_melody_examples(genre)
        assert len(melodies) > 0
        assert not melodies[0].lstrip().startswith("#")

    p1 = get_system_prompt("pad")
    p2 = get_system_prompt("pad")
    assert p1 == p2
    assert len(p1) > 50
