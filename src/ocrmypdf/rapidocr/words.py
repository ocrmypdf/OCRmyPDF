# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Splitting a recognized line of text into words."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from ocrmypdf._scripts import is_hangul
from ocrmypdf.rapidocr.geometry import Point, _lerp


@dataclass(frozen=True, slots=True)
class _ReadingEdges:
    """Corners of a line quad as seen by a reader of the line."""

    start_top: Point
    start_bottom: Point
    end_top: Point
    end_bottom: Point


def _reading_edges(quad: list[Point], textangle: float | None) -> _ReadingEdges:
    """Corners of a line quad in reading order, whatever the line's orientation."""
    tl, tr, br, bl = quad
    if textangle == 270:  # reads downward
        return _ReadingEdges(tr, tl, br, bl)
    return _ReadingEdges(tl, bl, tr, br)


@dataclass(frozen=True, slots=True)
class _WordQuad:
    """A word, its recognition score, and its quad in image pixels.

    ``space_after`` is that of :class:`~ocrmypdf.OcrElement`.
    """

    text: str
    score: float
    quad: list[Point]
    space_after: bool | None = None


def _words_from_text(
    text: str, score: float, quad: list[Point], textangle: float | None
) -> list[_WordQuad]:
    """Estimate word quads by dividing a line in proportion to character counts.

    Each word is given the line's score.
    """
    tokens = text.split()
    if not tokens:
        return []
    edges = _reading_edges(quad, textangle)
    total = sum(len(t) for t in tokens) + len(tokens) - 1
    words = []
    pos = 0
    for token in tokens:
        t0, t1 = pos / total, (pos + len(token)) / total
        words.append(
            _WordQuad(
                token,
                score,
                [
                    _lerp(edges.start_top, edges.end_top, t0),
                    _lerp(edges.start_top, edges.end_top, t1),
                    _lerp(edges.start_bottom, edges.end_bottom, t1),
                    _lerp(edges.start_bottom, edges.end_bottom, t0),
                ],
            )
        )
        pos += len(token) + 1
    for i in range(len(words) - 1):
        if _is_cjk_char(words[i].text[-1]) or _is_cjk_char(words[i + 1].text[0]):
            words[i] = replace(words[i], space_after=True)
    return words


def _is_cjk_char(char: str) -> bool:
    """Roughly: is this a character of a script written without spaces?"""
    return ord(char) >= 0x2E80 and not is_hangul(char)


def _page_order(text: str) -> list[int]:
    """The index of each character of a line, from left to right on the page."""
    if not any(unicodedata.bidirectional(char) in ('R', 'AL') for char in text):
        return list(range(len(text)))
    from fpdf.bidi import BidiParagraph

    characters = BidiParagraph(text=text).get_reordered_characters()
    return [char.character_index for char in characters]


def _join(a: _WordQuad, b: _WordQuad, textangle: float | None) -> _WordQuad:
    """Join two pieces of a word that are side by side on their line."""
    text = a.text + b.text
    score = (a.score * len(a.text) + b.score * len(b.text)) / len(text)
    if textangle == 270:  # reads downward
        upper, lower = sorted((a.quad, b.quad), key=lambda quad: quad[0][1])
        return _WordQuad(text, score, [*upper[:2], *lower[2:]])
    left, right = sorted((a.quad, b.quad), key=lambda quad: quad[0][0])
    return _WordQuad(text, score, [left[0], *right[1:3], left[3]])


def _words_of_line(
    text: str, pieces: list[_WordQuad], textangle: float | None
) -> list[_WordQuad]:
    """The words of a line, made from RapidOCR's word results for it.

    RapidOCR's words can be pieces of words: it divides a word after a wide
    letter, such as a bold 'm', and a line with CJK into its characters. The
    renderer follows each piece with a space, and the word cannot be found.
    They are also as they appear on the page, from left to right, so that
    words of right-to-left scripts are spelled backwards.

    The line's text has neither problem, so the words are taken from it, and
    their places from the pieces. Characters of scripts written without
    spaces stay divided, but note whether the text has a space after them.
    """
    order = [i for i in _page_order(text) if not text[i].isspace()]
    spans = []
    for piece in pieces:
        at, order = order[: len(piece.text)], order[len(piece.text) :]
        if not at or max(at) - min(at) + 1 != len(piece.text):
            return pieces  # not the characters of this text
        spans.append((min(at), max(at) + 1, piece))
    if order:
        return pieces
    words: list[_WordQuad] = []
    previous_end = 0
    for start, end, piece in sorted(spans, key=lambda span: span[0]):
        word = _WordQuad(text[start:end], piece.score, piece.quad)
        if words:
            divided = start == previous_end
            sides = (text[previous_end - 1], text[start])
            beside_cjk = any(_is_cjk_char(char) for char in sides)
            if divided and (not beside_cjk or any(is_hangul(char) for char in sides)):
                words[-1] = _join(words[-1], word, textangle)
            else:
                if beside_cjk:
                    words[-1] = replace(words[-1], space_after=not divided)
                words.append(word)
        else:
            words.append(word)
        previous_end = end
    return words


def _separate_words(word_quads: list[_WordQuad], min_gap: float) -> list[_WordQuad]:
    """Pull back the right edge of words that touch the next word.

    RapidOCR estimates word boxes by dividing the line between its
    characters, so neighbouring words can touch. The renderer follows each
    word with a space; when the next word starts before that space ends,
    text extractors join the two words. Only horizontal, left-to-right lines
    are adjusted, and never between characters of scripts written without
    spaces.
    """
    result = list(word_quads)
    for i in range(len(result) - 1):
        word, following = result[i], result[i + 1]
        if not word.text or not following.text:
            continue
        if _is_cjk_char(word.text[-1]) or _is_cjk_char(following.text[0]):
            continue
        quad, next_quad = word.quad, following.quad
        right = max(quad[1][0], quad[2][0])
        left = min(quad[0][0], quad[3][0])
        next_left = min(next_quad[0][0], next_quad[3][0])
        shift = right - (next_left - min_gap)
        if shift <= 0 or right - shift < left + 0.5 * (right - left):
            continue
        tl, tr, br, bl = quad
        result[i] = replace(
            word, quad=[tl, (tr[0] - shift, tr[1]), (br[0] - shift, br[1]), bl]
        )
    return result


def _squash(text: str) -> str:
    return ''.join(text.split())


def _align_word_results(
    txts: Sequence[str], word_results: Sequence[Any] | None
) -> list[Sequence[Any] | None]:
    """Match RapidOCR's word results to their lines.

    RapidOCR omits lines that have no word boxes from its word results, so
    when there are fewer word results than lines, match them up by text.
    """
    if not word_results:
        return [None] * len(txts)
    if len(word_results) == len(txts):
        return list(word_results)
    aligned: list[Sequence[Any] | None] = []
    j = 0
    for txt in txts:
        if j < len(word_results) and _squash(
            ''.join(str(w[0]) for w in word_results[j])
        ) == _squash(txt):
            aligned.append(word_results[j])
            j += 1
        else:
            aligned.append(None)
    return aligned


def word_confidences(
    text: str, words: Sequence[Sequence[str]], confs: Sequence[float], per_char: bool
) -> list[float]:
    """The confidence of each word RapidOCR made of a line.

    RapidOCR scores each character of a line, but gives its words the first
    of those scores in turn, not their own; this takes each word's own.

    Args:
        text: The line as recognized, spaces included.
        words: RapidOCR's words, as lists of their characters, in order;
            together they are the line's characters other than spaces.
        confs: Each character's score, indexed by position in ``text``.
        per_char: Whether RapidOCR returns each character as a word, as it
            does for lines with CJK.

    Returns:
        For each word, or for each character if ``per_char``, the mean score
        of its characters.

    Raises:
        ValueError: The words are not the line's characters.
    """
    if len(confs) != len(text):
        raise ValueError(f"{len(confs)} scores for {len(text)} characters")
    positions = iter(i for i, c in enumerate(text) if not c.isspace())
    out: list[float] = []
    for word in words:
        scores = []
        for char in word:
            i = next(positions, None)
            if i is None or text[i] != char:
                raise ValueError(f"word {''.join(word)!r} is not in {text!r}")
            scores.append(float(confs[i]))
        if per_char:
            out.extend(scores)
        elif scores:
            out.append(sum(scores) / len(scores))
    return out
