# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Join the pieces of words that an OCR engine divided."""

from __future__ import annotations

import unicodedata
from collections import defaultdict, deque

from ocrmypdf._scripts import is_hangul
from ocrmypdf.models.ocr_element import BoundingBox, OcrClass, OcrElement


def _characters_and_breaks(text: str) -> tuple[str, set[int]]:
    """Take the spaces out of a line.

    Returns:
        The other characters, and the positions among them that follow a space.
    """
    tokens = unicodedata.normalize('NFKC', text).split()
    breaks = set()
    position = 0
    for token in tokens:
        breaks.add(position)
        position += len(token)
    return ''.join(tokens), breaks


def _join(a: OcrElement, b: OcrElement) -> OcrElement:
    """Make one word of two."""
    boxes = [word.bbox for word in (a, b) if word.bbox is not None]
    bbox = None
    if boxes:
        bbox = BoundingBox(
            left=min(box.left for box in boxes),
            top=min(box.top for box in boxes),
            right=max(box.right for box in boxes),
            bottom=max(box.bottom for box in boxes),
        )
    scores = [
        (word.confidence, len(word.text))
        for word in (a, b)
        if word.confidence is not None
    ]
    confidence = None
    if scores:
        total = sum(length for _, length in scores)
        confidence = sum(score * length for score, length in scores) / total
    return OcrElement(
        ocr_class=OcrClass.WORD,
        bbox=bbox,
        text=a.text + b.text,
        confidence=confidence,
        direction=a.direction,
        language=a.language,
        font=a.font,
    )


def join_divided_words(page: OcrElement, text: str) -> None:
    """Join words of a page that its plain text does not separate.

    Tesseract often divides a Korean word into several hOCR words. Nothing in
    the hOCR shows this, as the gaps inside a word can be as wide as a space,
    but the plain text it writes at the same time has spaces only between
    words.

    Only words with Hangul on either side of the division are joined: Chinese
    and Japanese have no spaces to misplace, and the pieces of other scripts
    are left as the engine reported them. So are lines whose characters are
    not found in the text, as when the hOCR was edited.

    Args:
        page: The page, whose lines are modified in place.
        text: The OCR engine's plain text of the page.
    """
    if not any(is_hangul(char) for char in text):
        return
    breaks_of: defaultdict[str, deque[set[int]]] = defaultdict(deque)
    for text_line in text.splitlines():
        characters, breaks = _characters_and_breaks(text_line)
        breaks_of[characters].append(breaks)

    for line in page.lines:
        if not all(w.ocr_class == OcrClass.WORD and w.text for w in line.children):
            continue
        characters = ''.join(''.join(word.text.split()) for word in line.children)
        matches = breaks_of.get(characters)
        if not matches:
            continue
        breaks = matches.popleft()
        words: list[OcrElement] = []
        position = 0
        for word in line.children:
            if (
                words
                and position not in breaks
                and (is_hangul(words[-1].text[-1]) or is_hangul(word.text[0]))
            ):
                words[-1] = _join(words[-1], word)
            else:
                words.append(word)
            position += len(''.join(word.text.split()))
        line.children = words
