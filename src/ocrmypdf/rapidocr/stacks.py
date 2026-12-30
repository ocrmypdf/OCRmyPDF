# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Splitting tall boxes over columns of short table cells into their rows.

RapidOCR's detector merges a narrow table column of short cells, such as
"1", "2" and "<5", one per row, into one tall box. The box is taller than
wide, so RapidOCR turns it a quarter turn and reads it as one line of
vertical text: one character per row, often the wrong one. Often it reads
nothing at all, or reads so poorly that it drops the box, and the column's
cells are lost. Such a box is split into its rows here, and each row is read
again, upright.

Glossary:

- A *segment* is a run of inked pixel rows inside a box, between blank rows.
- A *row line* is a horizontal detection box: a cell of some table row, or
  a line of text.
- An *unread* box is a tall box that RapidOCR read as one character, or
  discarded for reading nothing or scoring under its text score.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from statistics import median
from typing import Any

from ocrmypdf.rapidocr.geometry import Point, _as_quad, _dist, _is_vertical, _page_slope
from ocrmypdf.rapidocr.ink import (
    INK_MIN_CONTRAST,
    X_HEIGHT_FRACTION,
    _erase_rules,
    _ink_metrics,
    _inked_runs,
    _lacks_ascenders,
)
from ocrmypdf.rapidocr.layout import DESCENDER_FRACTION, TEXT_HEIGHT_FRACTION
from ocrmypdf.rapidocr.words import _align_word_results

#: A segment that crosses the top or bottom edge of a tall box, with less
#: than this fraction of its height inside the box, is a clipped piece of
#: the cell above or below, which has a box of its own. On 300 dpi scans the
#: pieces inside were 4 to 21 pixels of 30-pixel digits; a cell of the box's
#: own that a tight box clips by a pixel or two keeps nearly all of its height.
STACK_CLIPPED = 0.8
#: Gaps between the cells of a stack are gaps between rows, at least this
#: fraction of the median segment height: 0.19 to 0.32 between table rows on
#: 300 dpi scans, against 0.05 to 0.15 at most between the letters of rotated
#: text.
STACK_ROW_GAP = 0.17
#: Specks of dust: segments with fewer dark pixels than STACK_SPECK times
#: the square of the median segment height, which a dash far exceeds.
STACK_SPECK = 0.02
#: A segment sits on a row when its centre lies within STACK_ROW_CENTRE of a
#: row line's thickness of the centre of that row line, beside the box, and
#: it is at most STACK_CELL_MAX times as tall as that line's text, from the
#: top of its capitals to the baseline. It is as tall as the row's cells when
#: it is at least STACK_CELL_MIN times as tall. A stack has at least
#: STACK_MIN_CELLS cells of full height; shorter segments, such as a dash,
#: may sit among them on their own rows. On 300 dpi scans, the cells of
#: stacks were 0.94 to 1.19 times as tall as the text beside them, single
#: rotated letters of a smaller font beside the table at most 0.77, and
#: pairs of letters run together 1.45 or more. Detection boxes are no
#: measure of a row's text: boxes of digits 32 pixels tall were 43 to 75
#: pixels thick, the thickest where descenders padded them.
STACK_ROW_CENTRE = 0.2
STACK_CELL_MIN = 0.85
STACK_CELL_MAX = 1.3
STACK_MIN_CELLS = 2
#: Rows of paper above and below a segment in its crop for the recognizer.
STACK_CROP_PAD = 4
#: Least mean recognition score of a stack's cells, read upright, for the
#: split to be believed: RapidOCR drops lines that score less.
STACK_MIN_SCORE = 0.5
#: Least fraction of an unread box's segments that must read credibly, as
#: text scoring at least RapidOCR's text score, for the box to be split.
STACK_MIN_CREDIBLE = 0.5


@dataclass(frozen=True, slots=True)
class _Reading:
    """What the recognizer read in a crop, and its score."""

    text: str
    score: float


#: Reads crops of text lines (BGR image arrays), one reading per crop.
Recognizer = Callable[[list[Any]], Sequence[_Reading]]


@dataclass(frozen=True, slots=True)
class _Lines:
    """RapidOCR's text lines on a page, in the pixels of the image it read."""

    #: Line quads, or None if no text was found
    boxes: Sequence[Any] | None
    txts: Sequence[str]
    scores: Sequence[float]
    #: Each line's (text, score, quad) word results, when recognized
    word_results: Sequence[Any] | None
    #: Quads of the boxes RapidOCR detected but discarded, for reading
    #: nothing or for scoring under its text score
    discarded: Sequence[Any] = ()


@dataclass(frozen=True, slots=True)
class _Suspect:
    """A tall box that may be a stack of cells."""

    quad: list[Point]
    #: Index of its line, or None if RapidOCR discarded it
    line: int | None
    #: Whether RapidOCR found no credible vertical reading of it: it read
    #: one character, or it discarded the box
    unread: bool


@dataclass(frozen=True, slots=True)
class _RowLine:
    """A horizontal detection box, as evidence of a table row."""

    quad: list[Point]
    text: str
    left: float
    right: float
    centre: Point
    thickness: float


@dataclass(frozen=True, slots=True)
class _OnRow:
    """How a segment sits on a table row."""

    #: Thickness of the nearest row line's box
    thickness: float
    #: Whether the segment is as tall as the row's text
    full: bool


@dataclass(frozen=True, slots=True)
class _Segment:
    """A run of inked rows inside a tall box, and the extent of its ink."""

    top: int
    bottom: int
    left: int
    right: int
    #: Dark pixels in it
    ink: int


@dataclass(frozen=True, slots=True)
class _Cell:
    """A table cell found in a tall box: its quad and its crop to read."""

    quad: list[Point]
    crop: Any


def _row_lines(quads: list[list[Point]], txts: Sequence[str]) -> list[_RowLine]:
    """The horizontal lines of a page, as evidence of its table rows."""
    rows = []
    for quad, text in zip(quads, txts, strict=True):
        if _is_vertical(quad) or not text.strip():
            continue
        tl, tr, br, bl = quad
        xs = [p[0] for p in quad]
        centre = (sum(xs) / 4, sum(p[1] for p in quad) / 4)
        thickness = (_dist(tl, bl) + _dist(tr, br)) / 2
        rows.append(_RowLine(quad, text, min(xs), max(xs), centre, thickness))
    return rows


class _TextHeights:
    """Heights of row lines' text, measured from their ink when first asked."""

    def __init__(self, image: Any, slope: float):
        self.image = image
        self.slope = slope
        self.heights: dict[int, float] = {}

    def __call__(self, row: _RowLine) -> float:
        """Height of a row line's text, from the top of capitals to the baseline."""
        if id(row) not in self.heights:
            ink = _ink_metrics(self.image, row.quad, row.left, self.slope)
            if ink is None:
                # As estimated from the padded detection box
                height = (TEXT_HEIGHT_FRACTION - DESCENDER_FRACTION) * row.thickness
            else:
                height = ink.baseline - ink.top
                if _lacks_ascenders(row.text):
                    height /= X_HEIGHT_FRACTION
            self.heights[id(row)] = height
        return self.heights[id(row)]


def _segments(image: Any, quad: list[Point]) -> tuple[list[_Segment], Any] | None:
    """Split the ink of a tall box into runs of inked rows.

    The box's columns are thresholded from somewhat above it to somewhat
    below, so that ink running on past its ends shows. Table rules are
    erased first: a vertical rule inside the box would join its rows.

    Returns:
        The segments inside the box, without clipped pieces of the cells
        above and below or specks, and which of the box's columns hold
        vertical rules; or None if the box has no clear ink.
    """
    import numpy as np

    img_h, img_w = image.shape[:2]
    x_start = max(0, int(min(p[0] for p in quad)))
    x_end = min(img_w, int(max(p[0] for p in quad)) + 1)
    top = max(0, int(min(p[1] for p in quad)))
    bottom = min(img_h, int(max(p[1] for p in quad)) + 1)
    if x_end - x_start < 4 or bottom - top < 4:
        return None
    # Enough rows beyond each end to see a whole cell there
    margin = x_end - x_start
    y_low, y_high = max(0, top - margin), min(img_h, bottom + margin)
    region = image[y_low:y_high, x_start:x_end]
    # Sparse ink: the narrow column of a '1' is inked in under a tenth of
    # its pixels
    lo, hi = np.percentile(region, (1, 99))
    if hi - lo < INK_MIN_CONTRAST:
        return None
    mask = region < (lo + hi) / 2
    erased = _erase_rules(mask)
    if erased is None:
        return None
    vertical = erased[2]
    profile = mask.sum(axis=1)
    peak = int(profile.max())
    if peak == 0:
        return None
    box_top, box_bottom = top - y_low, bottom - y_low
    segments = []
    for start, end in _inked_runs(profile > 0.02 * peak):
        inside = min(end, box_bottom) - max(start, box_top)
        if inside <= 0:
            continue
        crosses = start < box_top or end > box_bottom
        if crosses and inside < STACK_CLIPPED * (end - start):
            continue
        columns = np.nonzero(mask[start:end].any(axis=0))[0]
        segments.append(
            _Segment(
                y_low + start,
                y_low + end,
                x_start + int(columns[0]),
                x_start + int(columns[-1]) + 1,
                int(profile[start:end].sum()),
            )
        )
    if segments:
        height = median(s.bottom - s.top for s in segments)
        segments = [s for s in segments if s.ink >= STACK_SPECK * height**2]
    return segments, vertical


def _on_row(
    segment: _Segment,
    quad: list[Point],
    rows: list[_RowLine],
    slope: float,
    text_height: _TextHeights,
) -> _OnRow | None:
    """How a segment of a tall box sits on a table row beside the box.

    Returns:
        How it sits on the row, or None if it sits on no row.
    """
    left = min(p[0] for p in quad)
    right = max(p[0] for p in quad)
    x = (left + right) / 2
    y = (segment.top + segment.bottom) / 2
    height = segment.bottom - segment.top
    # Row lines beside the box on the segment's row, no shorter than it; the
    # nearest first, and those of its height before those of taller text.
    # Each is compared on its own: the measurement of a cell's text can be
    # misled by its marks or dense descenders, as of '*' or 'p'.
    beside = []
    for row in rows:
        if not (row.right <= left or row.left >= right):
            continue
        offset = abs(row.centre[1] + slope * (x - row.centre[0]) - y)
        if offset > STACK_ROW_CENTRE * row.thickness:
            continue
        text = text_height(row)
        if height <= STACK_CELL_MAX * text:
            beside.append((height < STACK_CELL_MIN * text, offset, row.thickness))
    if not beside:
        return None
    short, _, thickness = min(beside)
    return _OnRow(thickness, not short)


def _stack_cells(
    image: Any,
    quad: list[Point],
    rows: list[_RowLine],
    slope: float,
    text_height: _TextHeights,
) -> list[_Cell] | None:
    """The cells of a tall box, if it is a stack of short cells on rows."""
    import numpy as np

    found = _segments(image, quad)
    if found is None:
        return None
    segments, vertical = found
    if len(segments) < STACK_MIN_CELLS:
        return None
    height = median(s.bottom - s.top for s in segments)
    gaps = [b.top - a.bottom for a, b in zip(segments, segments[1:], strict=False)]
    if min(gaps) < STACK_ROW_GAP * height:
        return None
    on_rows = [_on_row(s, quad, rows, slope, text_height) for s in segments]
    if any(r is None for r in on_rows):
        return None
    if sum(1 for r in on_rows if r is not None and r.full) < STACK_MIN_CELLS:
        return None

    img_h, img_w = image.shape[:2]
    x_start = max(0, int(min(p[0] for p in quad)))
    x_end = min(img_w, int(max(p[0] for p in quad)) + 1)
    cells = []
    for segment, row in zip(segments, on_rows, strict=True):
        assert row is not None
        thickness = row.thickness
        # Pad the ink as the detector pads a line's box, so that the line's
        # box and baseline estimates hold
        pad = (1 - TEXT_HEIGHT_FRACTION) / 2 * thickness
        y = (segment.top + segment.bottom) / 2
        top = max(0.0, y - thickness / 2)
        bottom = min(float(img_h), y + thickness / 2)
        left = max(float(x_start), segment.left - pad)
        right = min(float(x_end), segment.right + pad)
        crop = image[
            max(0, segment.top - STACK_CROP_PAD) : segment.bottom + STACK_CROP_PAD,
            x_start:x_end,
        ].copy()
        crop[:, vertical] = 255
        cells.append(
            _Cell(
                [(left, top), (right, top), (right, bottom), (left, bottom)],
                np.ascontiguousarray(np.repeat(crop[:, :, None], 3, axis=2)),
            )
        )
    return cells


def _believable(readings: Sequence[_Reading]) -> bool:
    return all(r.text.strip() for r in readings) and (
        sum(r.score for r in readings) / len(readings) >= STACK_MIN_SCORE
    )


def _credible(
    cells: Sequence[_Cell], readings: Sequence[_Reading], text_score: float
) -> list[tuple[_Cell, _Reading]] | None:
    """The cells of an unread box that read credibly, if enough of them do."""
    credible = [
        (cell, reading)
        for cell, reading in zip(cells, readings, strict=True)
        if reading.text.strip() and reading.score >= text_score
    ]
    if len(credible) < STACK_MIN_CELLS:
        return None
    if len(credible) < STACK_MIN_CREDIBLE * len(cells):
        return None
    return credible


def _covers(quad: list[Point], cell: list[Point]) -> bool:
    """Whether a quad's bounds hold the centre of a cell's quad."""
    x = sum(p[0] for p in cell) / 4
    y = sum(p[1] for p in cell) / 4
    xs = [p[0] for p in quad]
    ys = [p[1] for p in quad]
    return min(xs) <= x <= max(xs) and min(ys) <= y <= max(ys)


def _suspects(lines: _Lines, quads: list[list[Point]]) -> list[_Suspect]:
    """The tall boxes that may be stacks of cells."""
    suspects = []
    for n, (quad, text) in enumerate(zip(quads, lines.txts, strict=True)):
        if not _is_vertical(quad):
            continue
        length = len(text.strip())
        if length > 1:
            suspects.append(_Suspect(quad, n, unread=False))
        elif length == 1:
            suspects.append(_Suspect(quad, n, unread=True))
    for box in lines.discarded:
        quad = _as_quad(box)
        if _is_vertical(quad):
            suspects.append(_Suspect(quad, None, unread=True))
    return suspects


def split_stacked_cells(
    lines: _Lines,
    image: Any,
    recognize: Recognizer,
    *,
    text_score: float = STACK_MIN_SCORE,
) -> _Lines:
    """Split tall boxes over columns of short table cells into their rows.

    A tall box is a stack of cells when its ink falls into segments separated
    by gaps as wide as those between table rows, and each segment sits on a
    row beside the box, no taller than that row's text, and most as tall.
    Only then are the segments read again, upright, all in one batch.

    The tall boxes considered are those RapidOCR read as vertical text, and
    those it could not read: read as one character, or discarded for reading
    nothing or scoring under its text score. A box read as vertical text is
    replaced by one horizontal line per segment if each reads as text, and
    credibly. Of an unread box, the segments that read as text scoring at
    least text_score become lines, if enough of them do; an unread box that is
    not split stays as RapidOCR left it, kept or discarded.

    Args:
        lines: RapidOCR's text lines, and the boxes it discarded, in the
            pixels of image.
        image: The image RapidOCR read, as a greyscale array.
        recognize: Reads crops of lines (BGR image arrays).
        text_score: Least score of a line RapidOCR keeps.

    Returns:
        The lines with stacks split, without word results for the new lines,
        and the cells of discarded boxes added at the end; or lines itself
        if there were no stacks.
    """
    boxes = lines.boxes
    if boxes is None or len(boxes) == 0:
        return lines
    quads = [_as_quad(box) for box in boxes]
    suspects = _suspects(lines, quads)
    if not suspects:
        return lines
    rows = _row_lines(quads, lines.txts)
    slope = _page_slope(boxes)
    text_height = _TextHeights(image, slope)
    stacks: list[tuple[_Suspect, list[_Cell]]] = []
    for suspect in suspects:
        cells = _stack_cells(image, suspect.quad, rows, slope, text_height)
        if cells:
            stacks.append((suspect, cells))
    if not stacks:
        return lines

    readings = list(recognize([c.crop for _, cells in stacks for c in cells]))
    if len(readings) != sum(len(cells) for _, cells in stacks):
        return lines
    accepted: list[tuple[_Suspect, list[tuple[_Cell, _Reading]]]] = []
    for suspect, cells in stacks:
        read, readings = readings[: len(cells)], readings[len(cells) :]
        if suspect.unread:
            found = _credible(cells, read, text_score)
        elif _believable(read):
            found = list(zip(cells, read, strict=True))
        else:
            found = None
        if found is not None:
            accepted.append((suspect, found))
    if not accepted:
        return lines

    # Tall boxes may overlap each other, or a cell's own box: a cell of an
    # unread box is left out where a line is read already
    covered = [row.quad for row in rows]
    covered += [c.quad for st, found in accepted if not st.unread for c, _ in found]
    split: dict[int, list[tuple[_Cell, _Reading]]] = {}
    added: list[tuple[_Cell, _Reading]] = []
    for suspect, found in accepted:
        if suspect.unread:
            found = [
                (cell, reading)
                for cell, reading in found
                if not any(_covers(quad, cell.quad) for quad in covered)
            ]
            covered += [cell.quad for cell, _ in found]
        if suspect.line is None:
            added += found
        else:
            split[suspect.line] = found
    if not split and not added:
        return lines

    words = _align_word_results(lines.txts, lines.word_results)
    out_boxes: list[Any] = []
    out_txts: list[str] = []
    out_scores: list[float] = []
    out_words: list[Sequence[Any] | None] = []
    for n, box in enumerate(boxes):
        if n not in split:
            out_boxes.append(box)
            out_txts.append(lines.txts[n])
            out_scores.append(lines.scores[n])
            out_words.append(words[n])
            continue
        for cell, reading in split[n]:
            out_boxes.append(cell.quad)
            out_txts.append(reading.text)
            out_scores.append(reading.score)
            out_words.append(None)
    for cell, reading in added:
        out_boxes.append(cell.quad)
        out_txts.append(reading.text)
        out_scores.append(reading.score)
        out_words.append(None)
    return _Lines(
        out_boxes,
        tuple(out_txts),
        tuple(out_scores),
        out_words if lines.word_results is not None else None,
    )
