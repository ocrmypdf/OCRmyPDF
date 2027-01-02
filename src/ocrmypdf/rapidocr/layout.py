# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Text lines, table rows and paragraphs from RapidOCR's results."""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from math import atan, degrees
from typing import Any

from ocrmypdf.hocrtransform import Baseline, BoundingBox, OcrClass, OcrElement
from ocrmypdf.rapidocr.geometry import (
    Point,
    Quad,
    _as_quad,
    _dist,
    _hull,
    _lerp,
    _line_textangle,
    _page_slope,
    _quad_dims,
)
from ocrmypdf.rapidocr.ink import (
    DESCENDER_LIMIT,
    _apply_ink,
    _fit_to_ink,
    _InkMetrics,
    _sized,
)
from ocrmypdf.rapidocr.words import (
    _align_word_results,
    _separate_words,
    _WordQuad,
    _words_from_text,
    _words_of_line,
)

#: Where the baseline sits in a detection box, as a fraction of the box height
#: above its bottom edge. Detection boxes are padded around the glyphs; this
#: was measured on 300 dpi Latin text.
BASELINE_FRACTION = 0.25
#: Height from the bottom of the descenders to the top of the ascenders, and
#: descender depth, as fractions of the detection box height.
TEXT_HEIGHT_FRACTION = 0.75
DESCENDER_FRACTION = 0.15

#: Least gap between words, as a fraction of the line's box height, so that
#: the space the renderer adds after each word does not overlap the next.
WORD_GAP_FRACTION = 0.25

#: Lines at least this many times longer than they are high are taken for
#: prose, which is stacked into paragraphs; shorter ones may be table cells.
WIDE_LINE_ASPECT = 8.0


#: A cell of a table row takes the row's geometry when its top lies within
#: ROW_SNAP of the row's text height of the row's, and its baseline does too
#: or lies lower by at most DESCENDER_LIMIT of it, as a dense descender
#: such as that of 'g' puts it. Rows need ROW_MIN_CELLS measured cells.
ROW_SNAP = 0.25
ROW_MIN_CELLS = 3
#: A row's slope is fitted through the baselines of at least
#: ROW_SLOPE_MIN_CELLS cells, from pairs at least ROW_SLOPE_SPAN line
#: thicknesses apart; fewer cells cannot outvote one mismeasured baseline. A fit
#: more than ROW_SLOPE_MAX_ANGLE degrees from the cells' own slope is not
#: believed.
ROW_SLOPE_MIN_CELLS = 5
ROW_SLOPE_SPAN = 4.0
ROW_SLOPE_MAX_ANGLE = 1.0
#: A line too short to show its own slope takes the page's, unless its own
#: differs by more than this many degrees, as a stamp's would. A box at least
#: OWN_SLOPE_MIN_ASPECT times longer than high shows its own: corner errors
#: tilt a cell of a few letters, not a heading.
OWN_SLOPE_MIN_ANGLE = 10.0
OWN_SLOPE_MIN_ASPECT = 5.0


def _row_slope(
    points: list[tuple[float, float]], fallback: float, min_span: float
) -> float:
    """The slope through a row's cell baselines, as (x, y) at the cells' centres.

    Detection boxes of short cells are too coarse to show a slope, but a row's
    cells span the table: the median slope between pairs of cells far enough
    apart is robust to the odd cell whose baseline was mismeasured.
    """
    from statistics import median

    if len(points) < ROW_SLOPE_MIN_CELLS:
        return fallback
    slopes = [
        (y2 - y1) / (x2 - x1)
        for (x1, y1), (x2, y2) in itertools.combinations(sorted(points), 2)
        if x2 - x1 >= min_span
    ]
    if len(slopes) < ROW_SLOPE_MIN_CELLS:
        return fallback
    slope = median(slopes)
    if abs(degrees(atan(slope) - atan(fallback))) > ROW_SLOPE_MAX_ANGLE:
        return fallback
    return slope


def _fit_row(
    cells: list[OcrElement], fits: list[_InkMetrics | None], height: float
) -> None:
    """Give the cells of a table row one baseline and text height.

    Each cell's ink is measured on its own, and so is its text height: a
    cell of digits reaches cap height, one of "ppm" only the x-height, and
    the dense descender of "kg" passes for its baseline. Cells that agree
    with the row's median take it, as do cells whose ink could not be
    measured; a cell of much larger or smaller text keeps its own fit.

    The row runs at the slope of its cells' baselines, or if they cannot
    show it, at the median of the cells' own slopes. Each cell keeps its own
    slope, about the point where it crosses the row at its centre.
    """
    from statistics import median

    level = [
        cell
        for cell in cells
        if cell.textangle is None and cell.baseline is not None and cell.bbox
    ]
    level_ids = {id(cell) for cell in level}
    measured = [
        (cell, ink, _sized(cell, ink))
        for cell, ink in zip(cells, fits, strict=True)
        if ink is not None and id(cell) in level_ids
    ]
    if len(measured) < ROW_MIN_CELLS:
        return
    x0 = min(cell.bbox.left for cell in level if cell.bbox)

    def centre(cell: OcrElement) -> tuple[float, float]:
        # The cell's centre, and the rise of its own baseline to it from its
        # left edge, where its metrics are measured
        assert cell.bbox is not None and cell.baseline is not None
        x = (cell.bbox.left + cell.bbox.right) / 2
        return x, cell.baseline.slope * (x - cell.bbox.left)

    row_slope = _row_slope(
        [
            (centre(cell)[0], ink.baseline + centre(cell)[1])
            for cell, ink, _ in measured
        ],
        median(cell.baseline.slope for cell in level if cell.baseline),
        ROW_SLOPE_SPAN * median(_thickness(cell) for cell in level),
    )

    def to_row(cell: OcrElement, y: float) -> float:
        x, rise = centre(cell)
        return y + rise - row_slope * (x - x0)

    def from_row(cell: OcrElement, y: float) -> float:
        x, rise = centre(cell)
        return y + row_slope * (x - x0) - rise

    top = median(to_row(cell, sized.top) for cell, _, sized in measured)
    baseline = median(to_row(cell, ink.baseline) for cell, ink, _ in measured)
    descent = median(ink.bottom - ink.baseline for _, ink, _ in measured)
    size = baseline - top
    thickness = median(_thickness(cell) for cell in level)
    by_cell = {id(cell): (ink, sized) for cell, ink, sized in measured}
    for cell in level:
        if id(cell) not in by_cell:
            if not 0.7 <= _thickness(cell) / thickness <= 1.4:
                continue
        else:
            ink, sized = by_cell[id(cell)]
            # A capital read as lowercase keeps the height of its ink
            off_top = min(
                abs(to_row(cell, sized.top) - top), abs(to_row(cell, ink.top) - top)
            )
            off_base = to_row(cell, ink.baseline) - baseline
            if off_top > ROW_SNAP * size or not (
                -ROW_SNAP * size <= off_base <= DESCENDER_LIMIT * size
            ):
                continue
        _apply_ink(
            cell,
            _InkMetrics(
                from_row(cell, top),
                from_row(cell, baseline),
                from_row(cell, baseline + descent),
            ),
            height,
        )


def _make_line(
    quad: list[Point],
    text: str,
    score: float,
    words: Sequence[Any] | None,
    width: float,
    height: float,
    language: str | None,
    page_slope: float | None = None,
) -> OcrElement:
    bbox = _hull(quad, width, height)
    # A single character, such as a narrow digit, does not show which way
    # its line runs, however tall its box
    textangle = _line_textangle(quad) if len(text.strip()) > 1 else None
    tl, tr, br, bl = quad
    thickness = (_dist(tl, bl) + _dist(tr, br)) / 2

    baseline = None
    x_size = x_descenders = None
    if textangle is None:
        dx = br[0] - bl[0]
        slope = (br[1] - bl[1]) / dx if dx > 0 else 0.0
        anchor = bl
        # A short box's slope is mostly the error in its corners
        if (
            page_slope is not None
            and _quad_dims(quad)[0] < OWN_SLOPE_MIN_ASPECT * thickness
            and abs(degrees(atan(slope) - atan(page_slope))) <= OWN_SLOPE_MIN_ANGLE
        ):
            slope = page_slope
            anchor = _lerp(bl, br, 0.5)
        # hOCR: y = slope * (x - bbox.left) + bbox.bottom + intercept
        y_at_left = anchor[1] - BASELINE_FRACTION * thickness
        y_at_left += slope * (bbox.left - anchor[0])
        baseline = Baseline(slope=slope, intercept=y_at_left - bbox.bottom)
        # The box height overstates the text size of a sloped line by its
        # rise; these metrics, across the line, let the renderer cap it.
        x_size = TEXT_HEIGHT_FRACTION * thickness
        x_descenders = DESCENDER_FRACTION * thickness

    if words:
        pieces = [
            _WordQuad(str(word_text), float(word_score), _as_quad(word_quad))
            for word_text, word_score, word_quad in words
        ]
        word_quads = _words_of_line(text, pieces, textangle)
    else:
        word_quads = _words_from_text(text, score, quad, textangle)

    if textangle is None:
        word_quads = _separate_words(word_quads, WORD_GAP_FRACTION * thickness)

    children = [
        OcrElement(
            ocr_class=OcrClass.WORD,
            bbox=_hull(word.quad, width, height),
            poly=word.quad,
            text=word.text,
            confidence=word.score,
            language=language,
            space_after=word.space_after,
        )
        for word in word_quads
        if word.text.strip()
    ]
    return OcrElement(
        ocr_class=OcrClass.LINE,
        bbox=bbox,
        poly=quad,
        text=text,
        confidence=score,
        baseline=baseline,
        textangle=textangle,
        language=language,
        x_size=x_size,
        x_descenders=x_descenders,
        children=children,
    )


def _thickness(line: OcrElement) -> float:
    """Height of a line's detection box, perpendicular to the line."""
    if line.poly and len(line.poly) == 4:
        tl, tr, br, bl = line.poly
        return (_dist(tl, bl) + _dist(tr, br)) / 2
    assert line.bbox is not None
    return min(line.bbox.width, line.bbox.height)


def _text_height(line: OcrElement) -> float:
    """Estimated text height of a line, from its detection box."""
    return TEXT_HEIGHT_FRACTION * _thickness(line)


def _centre_y(line: OcrElement) -> float:
    assert line.bbox is not None
    return (line.bbox.top + line.bbox.bottom) / 2


def _is_wide(line: OcrElement) -> bool:
    """Whether a horizontal line is long enough to be a line of prose.

    Table cells are short; lines of running text are long.
    """
    assert line.bbox is not None
    return line.textangle is None and line.bbox.width >= WIDE_LINE_ASPECT * (
        _thickness(line)
    )


def _same_row(a: OcrElement, b: OcrElement) -> bool:
    return abs(_centre_y(a) - _centre_y(b)) < 0.4 * _thickness(a)


def _is_table_cell(line: OcrElement, lines: list[OcrElement]) -> bool:
    """Whether a line has a short line beside it on its row."""
    assert line.bbox is not None
    for other in lines:
        if other is line or other.textangle is not None or _is_wide(other):
            continue
        assert other.bbox is not None
        apart = other.bbox.left >= line.bbox.right or other.bbox.right <= line.bbox.left
        if apart and _same_row(line, other):
            return True
    return False


def _is_tabular(paragraph: list[OcrElement], lines: list[OcrElement]) -> bool:
    """Whether most lines of a paragraph have short cells beside them."""
    cells = sum(_is_table_cell(line, lines) for line in paragraph)
    return 2 * cells > len(paragraph)


def _line_pitch(paragraph: list[OcrElement], line: OcrElement) -> float | None:
    """How far a horizontal line sits below the paragraph's last line.

    Returns the distance between the lines' centres, if the line could
    continue the paragraph: it is a normal line pitch below, overlaps it
    horizontally, and is of similar size. Otherwise returns None.
    """
    last = paragraph[-1]
    if last.textangle is not None or line.textangle is not None:
        return None
    assert last.bbox is not None and line.bbox is not None
    a, b = last.bbox, line.bbox
    # Detection boxes are padded and can overlap their neighbours, so compare
    # centres, scaled by the lines' text size rather than their hulls.
    ha = _text_height(last)
    hb = _text_height(line)
    pitch = (b.top + b.bottom - a.top - a.bottom) / 2
    overlap = min(a.right, b.right) - max(a.left, b.left)
    if (
        0.4 * ha < pitch < 2.0 * ha
        and overlap > 0.5 * min(a.width, b.width)
        and 0.7 < hb / ha < 1.4
        and abs(a.left - b.left) < 2.0 * ha + 0.5 * a.width
    ):
        return pitch
    return None


def _stack_paragraphs(lines: list[OcrElement]) -> list[list[OcrElement]]:
    """Stack lines of prose into paragraphs.

    A line joins the paragraph whose last line lies nearest above it, so
    paragraphs follow columns. Only long lines are stacked. A short line may
    end a paragraph whose left edge it shares, unless it is a table cell;
    every other short line is a paragraph of its own.
    """
    paragraphs: list[list[OcrElement]] = []
    for line in lines:
        wide = _is_wide(line)
        if wide or not _is_table_cell(line, lines):
            pitches = [
                (pitch, n)
                for n, paragraph in enumerate(paragraphs)
                if _is_wide(paragraph[-1])
                and (pitch := _line_pitch(paragraph, line)) is not None
                and (wide or _left_aligned(paragraph[-1], line))
            ]
            if pitches:
                paragraphs[min(pitches)[1]].append(line)
                continue
        paragraphs.append([line])
    return paragraphs


def _left_aligned(a: OcrElement, b: OcrElement) -> bool:
    assert a.bbox is not None and b.bbox is not None
    return abs(a.bbox.left - b.bbox.left) < _text_height(a)


def _split_rows(units: list[list[OcrElement]]) -> list[list[OcrElement]]:
    """Split single lines into rows, each read left to right."""
    rows: list[list[OcrElement]] = []
    for line in sorted((u[0] for u in units), key=_centre_y):
        if rows and _same_row(rows[-1][0], line):
            rows[-1].append(line)
        else:
            rows.append([line])
    return [sorted(row, key=lambda ln: ln.bbox.left if ln.bbox else 0) for row in rows]


@dataclass(frozen=True, slots=True)
class _Column:
    """Units whose horizontal extents overlap, and the extent they span."""

    left: float
    right: float
    units: list[list[OcrElement]]


@dataclass(frozen=True, slots=True)
class _Band:
    """Units side by side across the page, and the lowest bottom among them."""

    bottom: float
    units: list[list[OcrElement]]


def _unit_extent(unit: list[OcrElement]) -> tuple[float, float]:
    boxes = [ln.bbox for ln in unit if ln.bbox is not None]
    return min(b.left for b in boxes), max(b.right for b in boxes)


def _columns(units: list[list[OcrElement]]) -> list[_Column]:
    """Group units whose horizontal extents overlap into columns."""
    columns: list[_Column] = []
    for unit in sorted(units, key=lambda u: _unit_extent(u)[0]):
        left, right = _unit_extent(unit)
        if columns and left < columns[-1].right:
            last = columns[-1]
            last.units.append(unit)
            columns[-1] = _Column(last.left, max(last.right, right), last.units)
        else:
            columns.append(_Column(left, right, [unit]))
    return columns


def _columns_match(a: list[_Column], b: list[_Column]) -> bool:
    """Whether two bands have the same columns of prose."""
    return len(a) == len(b) > 1 and all(
        min(ca.right, cb.right) > max(ca.left, cb.left)
        for ca, cb in zip(a, b, strict=True)
    )


def _layout_blocks(lines: list[OcrElement]) -> list[list[OcrElement]]:
    """Arrange lines into blocks in reading order.

    Prose is stacked into paragraphs that follow its columns. The page is
    then cut into horizontal bands: a unit (paragraph or single line) joins
    the band above if its first line is centred above the band's bottom, so
    a band holds side-by-side columns of prose, or one row of a table.

    A band holding a paragraph of several lines is read column by column.
    Any other band is read row by row, each row a block of its cells from
    left to right, as a reader would read a table.
    """
    stacked = _stack_paragraphs(
        sorted(lines, key=lambda ln: ln.bbox.top if ln.bbox else 0)
    )
    # Long table cells stack like prose; when their rows hold short cells
    # too, they are a table column, and are read by rows instead.
    units: list[list[OcrElement]] = []
    for paragraph in stacked:
        if len(paragraph) > 1 and _is_tabular(paragraph, lines):
            units.extend([line] for line in paragraph)
        else:
            units.append(paragraph)
    units.sort(key=lambda u: u[0].bbox.top if u[0].bbox else 0)
    bands: list[_Band] = []
    for unit in units:
        bottom = max(ln.bbox.bottom for ln in unit if ln.bbox is not None)
        if bands and _centre_y(unit[0]) < bands[-1].bottom:
            last = bands[-1]
            last.units.append(unit)
            bands[-1] = _Band(max(last.bottom, bottom), last.units)
        else:
            bands.append(_Band(bottom, [unit]))
    # Bands of prose columns that line up, with paragraph breaks between
    # them, are one stretch of columns.
    merged: list[list[list[OcrElement]]] = []
    previous: list[_Column] | None = None
    for band in bands:
        members = band.units
        columns = _columns(members) if any(len(unit) > 1 for unit in members) else None
        if columns and previous and _columns_match(previous, columns):
            merged[-1].extend(members)
            previous = _columns(merged[-1])
        else:
            merged.append(members)
            previous = columns
    blocks: list[list[OcrElement]] = []
    for members in merged:
        if not any(len(unit) > 1 for unit in members):
            blocks.extend(_split_rows(members))
            continue
        # Read column by column, except that neighbouring columns of single
        # lines, such as labels and their values, are read by rows.
        singles: list[list[OcrElement]] = []
        for column in _columns(members):
            if all(len(unit) == 1 for unit in column.units):
                singles.extend(column.units)
                continue
            blocks.extend(_split_rows(singles))
            singles = []
            blocks.extend(sorted(column.units, key=lambda u: _centre_y(u[0])))
        blocks.extend(_split_rows(singles))
    return blocks


def rapidocr_to_ocr_tree(
    boxes: Sequence[Quad] | None,
    txts: Sequence[str] | None,
    scores: Sequence[float] | None,
    word_results: Sequence[Any] | None,
    width: float,
    height: float,
    dpi: float,
    language: str | None,
    *,
    page_number: int = 0,
    image: Any = None,
) -> OcrElement:
    """Convert RapidOCR output for one page into an OcrElement tree.

    Args:
        boxes: Line quads, clockwise from top left, in image pixels.
        txts: Line texts.
        scores: Line confidences, 0 to 1.
        word_results: For each line, a sequence of (text, score, quad) word
            results, as RapidOCR returns with ``return_word_box=True``. It may
            be missing, or lack entries for some lines; their word boxes are
            then estimated from the line.
        width: Image width in pixels.
        height: Image height in pixels.
        dpi: Image resolution.
        language: Tesseract language code to tag text with, for font choice.
        page_number: Page number to record.
        image: The page image as a greyscale array, if available. The ink of
            each horizontal line is then measured to fit its box and
            baseline to the glyphs; otherwise they are estimated from the
            padded detection box.

    Returns:
        A page containing paragraphs of lines of words.
    """
    page = OcrElement(
        ocr_class=OcrClass.PAGE,
        bbox=BoundingBox(left=0, top=0, right=width, bottom=height),
        dpi=float(dpi),
        page_number=page_number,
        language=language,
    )
    if boxes is None or txts is None or len(boxes) == 0:
        return page
    if scores is None:
        scores = [1.0] * len(txts)
    aligned_words = _align_word_results(txts, word_results)
    page_slope = _page_slope(boxes)

    lines = [
        _make_line(
            _as_quad(quad),
            str(text),
            float(score),
            words,
            width,
            height,
            language,
            page_slope,
        )
        for quad, text, score, words in zip(
            boxes, txts, scores, aligned_words, strict=True
        )
        if str(text).strip()
    ]
    blocks = _layout_blocks(lines)
    if image is not None:
        # After layout, which relies on the detection boxes' consistent size
        rows = [block for block in blocks if _on_one_row(block)]
        fits = {id(line): _fit_to_ink(line, image, height) for line in lines}
        for row in rows:
            _fit_row(row, [fits[id(cell)] for cell in row], height)
    for group in blocks:
        corners = [
            corner
            for ln in group
            if (b := ln.bbox) is not None
            for corner in ((b.left, b.top), (b.right, b.bottom))
        ]
        page.children.append(
            OcrElement(
                ocr_class=OcrClass.PARAGRAPH,
                bbox=_hull(corners, width, height),
                language=language,
                children=group,
            )
        )
    return page


def _is_row(paragraph: OcrElement) -> bool:
    """Whether a paragraph's lines are cells side by side on one row."""
    return _on_one_row(paragraph.children)


def _on_one_row(lines: list[OcrElement]) -> bool:
    """Whether lines are cells side by side on one row, from left to right."""
    return len(lines) > 1 and all(
        _same_row(a, b)
        and a.bbox is not None
        and b.bbox is not None
        and b.bbox.left >= a.bbox.left
        for a, b in zip(lines, lines[1:], strict=False)
    )
