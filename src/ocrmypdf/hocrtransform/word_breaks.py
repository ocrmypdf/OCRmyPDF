# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Take the breaks between words from an OCR engine's plain text."""

from __future__ import annotations

import unicodedata
from collections import defaultdict, deque

from ocrmypdf._scripts import is_hangul, is_unspaced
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
        space_after=b.space_after,
    )


def apply_word_breaks(page: OcrElement, text: str) -> None:
    """Separate the words of a page as its plain text does.

    Tesseract's hOCR does not tell whether there is a space between two words,
    and the gaps inside a word can be as wide as a space, but the plain text it
    writes at the same time has spaces only where it saw them. This matters in
    two cases:

    - Tesseract often divides a Korean word into several hOCR words. Those
      with Hangul on either side of the division are joined.
    - Chinese and Japanese are written without spaces, except where words are
      set apart on purpose. For words that have such characters on either side
      of the break, :attr:`OcrElement.space_after` is set.

    Words of other scripts are left as the engine reported them. So are lines
    whose characters are not found in the text, as when the hOCR was edited.

    Args:
        page: The page, whose lines are modified in place.
        text: The OCR engine's plain text of the page.
    """
    if not any(is_hangul(char) or is_unspaced(char) for char in text):
        return
    breaks_of: defaultdict[str, deque[set[int]]] = defaultdict(deque)
    for text_line in text.splitlines():
        characters, breaks = _characters_and_breaks(text_line)
        breaks_of[characters].append(breaks)

    for line in page.lines:
        if not all(w.ocr_class == OcrClass.WORD and w.text for w in line.children):
            continue
        characters, _ = _characters_and_breaks(
            ''.join(word.text for word in line.children)
        )
        matches = breaks_of.get(characters)
        if not matches:
            continue
        breaks = matches.popleft()
        words: list[OcrElement] = []
        position = 0
        for word in line.children:
            if words:
                separated = position in breaks
                sides = (words[-1].text[-1], word.text[0])
                if not separated and any(is_hangul(char) for char in sides):
                    words[-1] = _join(words[-1], word)
                else:
                    if any(is_unspaced(char) for char in sides):
                        words[-1].space_after = separated
                    words.append(word)
            else:
                words.append(word)
            position += len(_characters_and_breaks(word.text)[0])
        line.children = words
