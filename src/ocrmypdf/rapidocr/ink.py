# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Fitting a text line's box to the ink it covers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ocrmypdf.hocrtransform import Baseline, BoundingBox, OcrElement
from ocrmypdf.rapidocr.geometry import Point

#: Ink measurement: least contrast between paper and ink in a line's box,
#: and the width of the column strips its profile is gathered in.
INK_MIN_CONTRAST = 40
INK_STRIP_WIDTH = 50
#: A row of a line's box is a table rule when its longest dark run spans
#: this much of the box width, or is this many times the box height; boxes
#: with more than INK_RULE_THICKNESS of their height ruled are filled. A
#: column dark over INK_VERTICAL_RULE of the box height is a vertical rule.
INK_RULE_WIDTH = 0.9
INK_RULE_LENGTH = 3.0
INK_RULE_THICKNESS = 0.2
INK_VERTICAL_RULE = 0.85
#: A scanned rule's blurred edge: up to RULE_EDGE_ROWS rows or columns beside
#: a rule that are at least RULE_EDGE_DARK dark along the rule belong to it.
RULE_EDGE_ROWS = 2
RULE_EDGE_DARK = 0.4
#: A rule strikes through a line only with at least STRIKE_ROWS inked rows on
#: either side of it, not a stray row of another rule's edge.
STRIKE_ROWS = 3
#: Marks just above a line, such as accents, belong to it if they are at
#: most ACCENT_HEIGHT of its height above the baseline, separated from it by
#: at most ACCENT_GAP of that height.
ACCENT_GAP = 0.15
ACCENT_HEIGHT = 0.35
#: Descenders reach at most this far below the baseline, as a fraction of
#: the height above it, so that the line does not join the next one.
DESCENDER_LIMIT = 0.45
#: Lowercase letters that reach neither above the x-height nor much past
#: the baseline, and marks that stay within those letters' height. A line of
#: only these is sized from its x-height, taken as this fraction of the
#: height of capitals.
SHORT_LETTERS = frozenset('acemnorsuvwxzgpqy')
SHORT_MARKS = frozenset('.,-:;')
X_HEIGHT_FRACTION = 0.72


@dataclass(frozen=True, slots=True)
class _InkMetrics:
    """Where a line's ink lies, as y coordinates in image pixels."""

    top: float
    baseline: float
    bottom: float


def _ink_mask(
    image: Any, quad: list[Point], left: float, slope: float
) -> tuple[Any, int] | None:
    """Threshold a line's padded box, sheared so that the line runs level.

    Returns:
        The dark pixels, one row per offset across the line, and the offset
        of the first row; or None if the box is too small or has no contrast.
    """
    import numpy as np

    img_h, img_w = image.shape[:2]
    offsets = [p[1] - slope * (p[0] - left) for p in quad]
    p_min, p_max = int(min(offsets)), int(max(offsets)) + 1
    x_start = max(0, int(min(p[0] for p in quad)))
    x_end = min(img_w, int(max(p[0] for p in quad)) + 1)
    rows = p_max - p_min
    if rows < 4 or x_end - x_start < 4:
        return None
    y_low = max(0, int(min(p[1] for p in quad)))
    y_high = min(img_h, int(max(p[1] for p in quad)) + 1)
    region = image[y_low:y_high, x_start:x_end]
    lo, hi = np.percentile(region, (5, 95))
    if hi - lo < INK_MIN_CONTRAST:
        return None
    threshold = (lo + hi) / 2

    mask = np.zeros((rows, x_end - x_start), dtype=bool)
    for x0 in range(x_start, x_end, INK_STRIP_WIDTH):
        x1 = min(x_end, x0 + INK_STRIP_WIDTH)
        shift = round(p_min + slope * ((x0 + x1) / 2 - left))
        top, bottom = max(0, shift), min(img_h, shift + rows)
        if bottom <= top:
            continue
        mask[top - shift : bottom - shift, x0 - x_start : x1 - x_start] = (
            image[top:bottom, x0:x1] < threshold
        )
    return mask, p_min


def _longest_runs(mask: Any) -> Any:
    """Length of the longest run of dark pixels in each row of a mask."""
    import numpy as np

    longest = np.zeros(mask.shape[0], dtype=np.int64)
    for i, row in enumerate(mask):
        if not row.any():
            continue
        edges = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
        longest[i] = (np.nonzero(edges == -1)[0] - np.nonzero(edges == 1)[0]).max()
    return longest


def _erase_rules(mask: Any) -> tuple[Any, Any, Any] | None:
    """Erase the ruled lines of a table that cross a line's box.

    A glyph is at most about an em wide and never spans the padded box from
    top to bottom, so a longer dark run across the box is a horizontal rule,
    and a column dark nearly all the way down it is a vertical one.

    Returns:
        Which rows held horizontal rules, without and with their blurred
        edges, and which columns held vertical ones; or None if the box is
        filled rather than ruled.
    """
    import numpy as np

    rows, width = mask.shape
    longest = _longest_runs(mask)
    core = (longest >= INK_RULE_WIDTH * width) | (longest >= INK_RULE_LENGTH * rows)
    if core.sum() > INK_RULE_THICKNESS * rows:
        return None
    rules = core.copy()
    _grow_rules(rules, mask)
    mask[rules] = False
    vertical = np.zeros(width, dtype=bool)
    if not rules.all():
        kept = mask[~rules]
        vertical = kept.mean(axis=0) >= INK_VERTICAL_RULE
        _grow_rules(vertical, kept.T)
        mask[:, vertical] = False
    return core, rules, vertical


def _grow_rules(rules: Any, lines: Any) -> None:
    """Add the blurred edges of rules: the dark rows beside them.

    Args:
        rules: Which rows of ``lines`` are rules; updated in place.
        lines: The dark pixels, one row per row (or column) of the box.
    """
    core = rules.nonzero()[0]
    for step in range(1, RULE_EDGE_ROWS + 1):
        for i in core:
            for j in (i - step, i + step):
                # Only a run that reaches back to the rule, dark along it
                if not 0 <= j < len(rules) or rules[j]:
                    continue
                if not all(rules[k] for k in range(min(i, j) + 1, max(i, j))):
                    continue
                if lines[j][lines[i]].mean() >= RULE_EDGE_DARK:
                    rules[j] = True


def _inked_runs(inked: Any) -> list[tuple[int, int]]:
    """The runs of consecutive inked rows, as (start, end) row ranges."""
    import numpy as np

    edges = np.diff(np.concatenate(([0], inked.astype(np.int8), [0])))
    starts = np.nonzero(edges == 1)[0]
    ends = np.nonzero(edges == -1)[0]
    return [(int(s), int(e)) for s, e in zip(starts, ends, strict=True)]


def _ink_metrics(
    image: Any, quad: list[Point], left: float, slope: float
) -> _InkMetrics | None:
    """Measure where a line's ink lies inside its padded detection box.

    Dark pixels are counted along the line's slope, after erasing any table
    rules, to give a profile across the line. The profile falls into runs of
    inked rows separated by blank ones. Padded boxes reach into neighbouring
    lines, but are centred on their own, so the line is the run with the
    most ink across the middle of the box, together with small marks just
    above it, such as accents. Its last densely inked row is the baseline,
    since descenders are sparse.

    Returns:
        The ink's top, baseline and bottom where the line crosses x = left,
        or None if the box holds no clear line of ink.
    """
    measured = _ink_mask(image, quad, left, slope)
    if measured is None:
        return None
    mask, p_min = measured
    unerased = mask.copy()
    erased = _erase_rules(mask)
    if erased is None:
        return None
    core, rules, vertical = erased
    rows = mask.shape[0]
    profile = mask.sum(axis=1)
    peak = int(profile.max())
    if peak == 0:
        return None

    inked = profile > 0.02 * peak
    # A rule with ink on both sides strikes through the line: letters, not
    # the rule's own blurred edge running into the edge of the box
    beside = unerased[:, ~vertical].sum(axis=1) > 0.02 * peak
    side = STRIKE_ROWS
    for c_start, c_end in _inked_runs(core):
        if (
            c_start >= side
            and c_end + side <= rows
            and beside[c_start - side : c_start].all()
            and beside[c_end : c_end + side].all()
        ):
            r_start, r_end = c_start, c_end
            while r_start > 0 and rules[r_start - 1]:
                r_start -= 1
            while r_end < rows and rules[r_end]:
                r_end += 1
            inked[r_start:r_end] = True
    runs = _inked_runs(inked)
    middle = [r for r in runs if r[0] < 0.75 * rows and r[1] > 0.25 * rows]
    if not middle:
        return None
    line = max(middle, key=lambda r: int(profile[r[0] : r[1]].sum()))
    start, end = line
    core = profile[start:end]
    dense = [i for i, v in enumerate(core) if v >= 0.3 * core.max()]
    baseline = start + dense[-1] + 1
    height = baseline - start
    above = [r for r in runs if r[1] <= start]
    if above:
        a_start, a_end = above[-1]
        # Marks that run on past the top of the box are the descenders of
        # the line above
        if (
            a_start > 0
            and start - a_end <= ACCENT_GAP * height
            and a_end - a_start <= ACCENT_HEIGHT * height
        ):
            start = a_start
    end = min(end, baseline + int(DESCENDER_LIMIT * height))
    if end - start < 0.25 * rows:
        return None
    return _InkMetrics(
        float(p_min + start), float(p_min + baseline), float(p_min + end)
    )


def _lacks_ascenders(text: str) -> bool:
    """Whether a line's text is lowercase letters that stay within x-height."""
    chars = [c for c in text if not c.isspace()]
    return any(c in SHORT_LETTERS for c in chars) and all(
        c in SHORT_LETTERS or c in SHORT_MARKS for c in chars
    )


def _measure_ink(line: OcrElement, image: Any) -> _InkMetrics | None:
    """Measure where a horizontal line's ink lies, at its box's left edge."""
    if line.textangle is not None or line.baseline is None or not line.poly:
        return None
    assert line.bbox is not None
    return _ink_metrics(image, line.poly, line.bbox.left, line.baseline.slope)


def _sized(line: OcrElement, ink: _InkMetrics) -> _InkMetrics:
    """A line's ink metrics, as the renderer should size its text.

    The renderer sizes text from its top to its baseline, so the top of a
    line whose letters have no ascenders, such as "ppm", is raised to where
    capitals would reach.
    """
    if not _lacks_ascenders(line.text or ''):
        return ink
    x_height = ink.baseline - ink.top
    return _InkMetrics(
        ink.baseline - x_height / X_HEIGHT_FRACTION, ink.baseline, ink.bottom
    )


def _apply_ink(line: OcrElement, ink: _InkMetrics, height: float) -> None:
    """Set a horizontal line's box and baseline from where its ink lies."""
    assert line.bbox is not None and line.baseline is not None
    bbox, slope = line.bbox, line.baseline.slope
    rise = slope * bbox.width
    line.bbox = BoundingBox(
        left=bbox.left,
        top=max(0.0, ink.top + min(0.0, rise)),
        right=bbox.right,
        bottom=min(height, ink.bottom + max(0.0, rise)),
    )
    line.baseline = Baseline(slope=slope, intercept=ink.baseline - line.bbox.bottom)
    line.x_size = ink.bottom - ink.top
    line.x_descenders = ink.bottom - ink.baseline


def _fit_to_ink(line: OcrElement, image: Any, height: float) -> _InkMetrics | None:
    """Fit a horizontal line's box and baseline to its ink.

    The renderer sizes text from the line box. Padded detection boxes size it
    so large that text extractors merge the lines of neighbouring table rows
    into one block, and read tables column by column.

    Returns:
        The ink's metrics as measured, or None if the line was left as it was.
    """
    ink = _measure_ink(line, image)
    if ink is not None:
        _apply_ink(line, _sized(line, ink), height)
    return ink
