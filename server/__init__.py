"""Juno server package."""

from typing import Any

from .models import GenerateRequest, Layer, Note, Sample, SoundType

__all__ = [
    "GenerateRequest",
    "Layer",
    "Note",
    "Sample",
    "SoundType",
]


def __getattr__(name: str) -> Any:
    if name in ("SamplePlayer", "get_player"):
        from . import player

        return getattr(player, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
