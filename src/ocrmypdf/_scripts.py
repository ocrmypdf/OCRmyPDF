# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Properties of writing systems."""

from __future__ import annotations

_HANGUL_RANGES = (
    (0x1100, 0x11FF),  # Hangul Jamo
    (0x3130, 0x318F),  # Hangul Compatibility Jamo
    (0xA960, 0xA97F),  # Hangul Jamo Extended-A
    (0xAC00, 0xD7AF),  # Hangul Syllables
    (0xD7B0, 0xD7FF),  # Hangul Jamo Extended-B
    (0xFFA0, 0xFFDC),  # Halfwidth Hangul
)


def is_hangul(char: str) -> bool:
    """Whether a character is Korean Hangul.

    Fonts and vertical text treat Hangul like Chinese and Japanese, but Korean
    is written with spaces between words.
    """
    cp = ord(char)
    return any(low <= cp <= high for low, high in _HANGUL_RANGES)
