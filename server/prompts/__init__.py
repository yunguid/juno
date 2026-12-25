"""
Prompt library for LLM music generation.

This module provides genre-specific chord progressions and melody examples
organized into separate files for easy maintenance and extension.
"""

from .loader import (
    GENRES,
    get_chord_examples,
    get_melody_examples,
    get_random_chord_example,
    get_random_melody_example,
    get_system_prompt,
)

__all__ = [
    "GENRES",
    "get_chord_examples",
    "get_melody_examples",
    "get_random_chord_example",
    "get_random_melody_example",
    "get_system_prompt",
]


