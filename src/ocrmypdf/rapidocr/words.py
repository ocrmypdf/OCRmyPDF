# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Splitting a recognized line of text into words."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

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
    """A word, its recognition score, and its quad in image pixels."""

    text: str
    score: float
    quad: list[Point]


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
    return words


def _is_cjk_char(char: str) -> bool:
    """Roughly: is this a character of a script written without spaces?"""
    return ord(char) >= 0x2E80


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
        result[i] = _WordQuad(
            word.text,
            word.score,
            [tl, (tr[0] - shift, tr[1]), (br[0] - shift, br[1]), bl],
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
