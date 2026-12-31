# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Page orientation, judged by which way up the text of a page can be read.

Tesseract recognizes text that is upright, and text that runs along the side of
the page, downward and sometimes upward. It does not recognize text that is
upside down. So reading a page at most twice, as it is and upside down, tells
all four orientations apart: the wrong way up, few words are recognized with
confidence.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from ocrmypdf._plausibility._signals import script_of
from ocrmypdf.models.ocr_element import OcrElement
from ocrmypdf.pluginspec import OrientationConfidence

#: A word counts if it was recognized with this confidence and has this many
#: letters. Shorter words and numbers are often found in text that is the wrong
#: way up. In Chinese, Japanese and Korean most words are short.
MIN_WORD_CONFIDENCE = 0.6
MIN_WORD_LETTERS = 3
MIN_CJK_WORD_LETTERS = 2

#: Highest confidence, about that of Tesseract's orientation detection for a
#: full page of text.
MAX_CONFIDENCE = 30.0
#: Enough to call a page upright without looking at it upside down as well. Some
#: upside down pages reach about 20 on their own, for example in Bulgarian.
SURE_CONFIDENCE = 25.0
#: Letters and lines needed for it. A caption or a stamp in the margin says
#: little about the page.
FULL_CONFIDENCE_LETTERS = 60
FULL_CONFIDENCE_LINES = 3
#: Share of the page's letters needed for it. In a language that Tesseract was
#: not told to expect, some words seem to be readable the wrong way up.
FULL_CONFIDENCE_SHARE = 0.5


@dataclass(frozen=True, slots=True)
class _Evidence:
    """The text on a page that speaks for one orientation.

    Attributes:
        letters: Number of letters in words that count.
        lines: Number of lines with such words.
        share: Share of these letters in all letters found on the page.
    """

    letters: int = 0
    lines: int = 0
    share: float = 0.0


def _count_letters(word: OcrElement) -> int:
    return sum(c.isalpha() for c in word.text)


def _is_cjk(word: OcrElement) -> bool:
    return any(script_of(c) == 'CJK' for c in word.text)


def _word_counts(word: OcrElement) -> bool:
    min_letters = MIN_CJK_WORD_LETTERS if _is_cjk(word) else MIN_WORD_LETTERS
    return (
        (word.confidence or 0.0) >= MIN_WORD_CONFIDENCE
        and _count_letters(word) >= min_letters
        and not any(c.isdigit() for c in word.text)
    )


def _line_angle(line: OcrElement) -> int:
    """How far the text of a line is turned clockwise."""
    if line.textangle:
        return round(-line.textangle / 90) * 90 % 360
    # If most of the text on a page runs downward, Tesseract takes it for
    # upright text in vertical writing and reports no angle
    if line.bbox is not None and line.bbox.height > line.bbox.width:
        return 90
    return 0


def _find_evidence(page: OcrElement, page_angle: int) -> dict[int | None, _Evidence]:
    """Sort the text of a page by the page orientation it speaks for.

    Args:
        page: The recognized page.
        page_angle: How far the page was turned before it was recognized.

    Returns:
        The evidence for each angle by which the page content may be turned
        clockwise. Chinese, Japanese and Korean text that runs downward is
        listed for None, because it is either sideways or in vertical writing.
    """
    lines: dict[int | None, list[int]] = defaultdict(list)
    for line in page.lines:
        words = [word for word in line.words if _word_counts(word)]
        if not words:
            continue
        angle: int | None = (_line_angle(line) - page_angle) % 360
        if _line_angle(line) == 90 and any(map(_is_cjk, words)):
            angle = None
        lines[angle].append(sum(map(_count_letters, words)))
    total = sum(map(_count_letters, page.words))
    return {
        angle: _Evidence(sum(letters), len(letters), sum(letters) / total)
        for angle, letters in lines.items()
    }


def orientation_from_text(
    as_is: OcrElement, upside_down: OcrElement | None = None
) -> OrientationConfidence:
    """Decide page orientation from the text that was recognized.

    Args:
        as_is: The page, recognized as it is.
        upside_down: The page, recognized after a half turn.

    Returns:
        The orientation in which the most letters were recognized with
        confidence. How sure that is depends on how many letters speak for
        another orientation, and on how much of the page could be read.
    """
    found = _find_evidence(as_is, 0)
    if upside_down is not None:
        # Sideways text may have been recognized both times
        for angle, evidence in _find_evidence(upside_down, 180).items():
            found[angle] = max(
                found.get(angle, _Evidence()), evidence, key=lambda e: e.letters
            )
    ranked = sorted(found, key=lambda angle: found[angle].letters, reverse=True)
    if not ranked or ranked[0] is None:
        return OrientationConfidence(angle=0, confidence=0.0)
    best = found[ranked[0]]
    second = found[ranked[1]] if len(ranked) > 1 else _Evidence()
    confidence = (
        MAX_CONFIDENCE
        * (1 - second.letters / best.letters)
        * min(1.0, best.letters / FULL_CONFIDENCE_LETTERS)
        * min(1.0, best.lines / FULL_CONFIDENCE_LINES)
        * min(1.0, best.share / FULL_CONFIDENCE_SHARE)
    )
    return OrientationConfidence(angle=ranked[0], confidence=confidence)
