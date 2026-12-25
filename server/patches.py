"""Patch database management for MONTAGE M sounds."""

import json
from pathlib import Path

from .logger import get_logger
from .models import Patch, PatchCategory, SoundType

log = get_logger("patches")

# Category recommendations by sound type
SOUND_TYPE_CATEGORIES = {
    SoundType.BASS: ["Bass"],
    SoundType.PAD: ["Pad/Choir", "Strings", "Syn Comp", "Piano"],
    SoundType.LEAD: [
        "Syn Lead",
        "Keyboard",
        "Piano",
        "Organ",
        "Guitar",
        "Woodwind",
        "Brass",
        "Ethnic",
    ],
}

# Caches for loaded patches and metadata
_patches: list[Patch] = []
_patches_by_id: dict[str, Patch] = {}
_categories: list[PatchCategory] = []
_categories_by_id: dict[str, PatchCategory] = {}
_defaults: dict[str, str] = {}


def _get_data_path() -> Path:
    """Get path to the data directory."""
    return Path(__file__).parent / "data"


def _clear_patch_caches() -> None:
    """Clear all loaded patch caches in place."""
    _patches.clear()
    _patches_by_id.clear()
    _categories.clear()
    _categories_by_id.clear()
    _defaults.clear()


def load_patches() -> None:
    """Load patches, categories, and defaults from JSON file."""
    data_path = _get_data_path() / "patches.json"

    if not data_path.exists():
        log.warning(f"Patches file not found: {data_path}")
        _clear_patch_caches()
        return

    try:
        with data_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)

        loaded_patches = [Patch(**p) for p in data.get("patches", [])]
        loaded_categories = [PatchCategory(**c) for c in data.get("categories", [])]
        raw_defaults = data.get("defaults", {})

        _clear_patch_caches()
        _patches.extend(loaded_patches)
        _patches_by_id.update((patch.id, patch) for patch in _patches)
        _categories.extend(loaded_categories)
        _categories_by_id.update((cat.id.lower(), cat) for cat in _categories)
        if isinstance(raw_defaults, dict):
            _defaults.update((str(k).lower(), str(v)) for k, v in raw_defaults.items())

        log.info(f"Loaded {len(_patches)} patches in {len(_categories)} categories")
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        log.error(f"Failed to load patches: {exc}")
        _clear_patch_caches()


def _resolve_category_name(category: str) -> str:
    """Resolve a category filter given by either category name or category ID."""
    cat_lower = category.lower()
    matched = _categories_by_id.get(cat_lower)
    if matched is not None:
        return matched.name.lower()
    return cat_lower


def get_patches(
    category: str | None = None,
    sub_category: str | None = None,
    search: str | None = None,
    sound_type: SoundType | None = None,
    all_sounds: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Patch], int]:
    """Get patches with optional filtering and clamped pagination.

    Returns (patches, total_count).
    """
    if not _patches:
        load_patches()

    offset = max(0, offset)
    limit = max(1, min(limit, 500))

    filtered = _patches

    # Filter by category (accepts either category name or category ID)
    if category:
        target_category = _resolve_category_name(category)
        filtered = [p for p in filtered if p.category.lower() == target_category]

    # Filter by sub category
    if sub_category:
        sub_lower = sub_category.lower()
        filtered = [
            p for p in filtered if p.sub_category and p.sub_category.lower() == sub_lower
        ]

    # Filter by sound type (recommended categories) unless showing all sounds
    if not all_sounds and sound_type and sound_type in SOUND_TYPE_CATEGORIES:
        recommended = SOUND_TYPE_CATEGORIES[sound_type]
        filtered = [p for p in filtered if p.category in recommended]

    # Filter by search term
    if search:
        search_lower = search.lower()
        filtered = [
            p
            for p in filtered
            if search_lower in p.name.lower()
            or search_lower in p.category.lower()
            or (p.sub_category and search_lower in p.sub_category.lower())
            or any(search_lower in tag.lower() for tag in p.tags)
        ]

    total = len(filtered)
    filtered = filtered[offset : offset + limit]
    return filtered, total


def get_patch_by_id(patch_id: str) -> Patch | None:
    """Get a single patch by ID in O(1) time."""
    if not _patches_by_id:
        load_patches()
    return _patches_by_id.get(patch_id)


def get_default_patch_id(sound_type: str | SoundType) -> str | None:
    """Get the default patch ID configured for a sound type."""
    if not _patches:
        load_patches()
    key = sound_type.value if isinstance(sound_type, SoundType) else str(sound_type).lower()
    return _defaults.get(key)


def get_categories() -> list[PatchCategory]:
    """Get all categories with accurate patch counts matched by canonical category name."""
    if not _categories:
        load_patches()

    counts_by_name: dict[str, int] = {}
    for patch in _patches:
        key = patch.category.lower()
        counts_by_name[key] = counts_by_name.get(key, 0) + 1

    return [
        PatchCategory(id=c.id, name=c.name, count=counts_by_name.get(c.name.lower(), 0))
        for c in _categories
    ]


def get_subcategories(category: str | None = None) -> list[str]:
    """Get sub categories, optionally filtered by main category name or ID."""
    if not _patches:
        load_patches()

    target_category = _resolve_category_name(category) if category else None
    subs = set()
    for patch in _patches:
        if target_category and patch.category.lower() != target_category:
            continue
        if patch.sub_category:
            subs.add(patch.sub_category)
    return sorted(subs)


# Load patches on module import
load_patches()
