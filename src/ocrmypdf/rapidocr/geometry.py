# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Geometry of RapidOCR's text boxes: quads, line angles and page skew."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import atan2, degrees, hypot, radians, tan

from ocrmypdf.hocrtransform import BoundingBox

#: RapidOCR turns a crop to read it when it is this much taller than wide.
VERTICAL_ASPECT = 1.5

#: Text line evidence for skew and orientation: boxes at least this many times
#: longer than they are thick.
LINE_ASPECT = 3.0


Point = tuple[float, float]
Quad = Sequence[Sequence[float]]


def _as_quad(quad: Quad) -> list[Point]:
    return [(float(p[0]), float(p[1])) for p in quad]


def _dist(a: Point, b: Point) -> float:
    return hypot(a[0] - b[0], a[1] - b[1])


def _quad_dims(quad: list[Point]) -> tuple[float, float]:
    """Width and height of a quad as RapidOCR measures them for cropping."""
    tl, tr, br, bl = quad
    return max(_dist(tl, tr), _dist(bl, br)), max(_dist(tl, bl), _dist(tr, br))


def _is_vertical(quad: list[Point]) -> bool:
    width, height = _quad_dims(quad)
    return width <= 0 or height / width >= VERTICAL_ASPECT


def _hull(points: Sequence[Point], width: float, height: float) -> BoundingBox:
    """Axis-aligned bounding box of points, clamped to the page."""
    xs = [min(max(p[0], 0.0), width) for p in points]
    ys = [min(max(p[1], 0.0), height) for p in points]
    return BoundingBox(left=min(xs), top=min(ys), right=max(xs), bottom=max(ys))


def _lerp(a: Point, b: Point, t: float) -> Point:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _line_textangle(quad: list[Point]) -> float | None:
    """Rotation of a line's text, counterclockwise in degrees (hOCR textangle).

    RapidOCR turns vertical crops a quarter turn counterclockwise before
    reading them, so it reads vertical lines downward.
    """
    return 270 if _is_vertical(quad) else None


@dataclass(frozen=True, slots=True)
class _LineShape:
    """A detection box that is long enough to be a line of text."""

    quad: list[Point]
    length: float
    vertical: bool


def _line_shape(raw: Quad, min_aspect: float = LINE_ASPECT) -> _LineShape | None:
    """Describe a box, if it is long enough to be a line."""
    quad = _as_quad(raw)
    width, height = _quad_dims(quad)
    long, short = max(width, height), min(width, height)
    if short <= 0 or long < min_aspect * short:
        return None
    return _LineShape(quad, long, height > width)


def _weighted_median(values: list[tuple[float, float]]) -> float:
    values.sort()
    half = sum(w for _, w in values) / 2
    running = 0.0
    for value, weight in values:
        running += weight
        if running >= half:
            return value
    return values[-1][0]


def _line_angles(
    quads: Sequence[Quad] | None, min_aspect: float = LINE_ASPECT
) -> list[tuple[float, float]]:
    """Angles of horizontal lines, in degrees downhill, with their lengths."""
    angles = []
    for raw in quads if quads is not None else ():
        shape = _line_shape(raw, min_aspect)
        if shape is None or shape.vertical:
            continue
        tl, tr, br, bl = shape.quad
        dx = (tr[0] - tl[0]) + (br[0] - bl[0])
        dy = (tr[1] - tl[1]) + (br[1] - bl[1])
        angle = degrees(atan2(dy, dx))
        if abs(angle) < 30:
            angles.append((angle, shape.length))
    return angles


def estimate_skew_angle(quads: Sequence[Quad] | None) -> float:
    """Estimate page skew from detected line quads.

    Takes the length-weighted median angle of long horizontal lines.

    Returns:
        The counterclockwise rotation in degrees that straightens the page,
        as PIL's ``Image.rotate()`` expects: positive when lines run downhill
        to the right. 0.0 if there are no usable lines.
    """
    angles = _line_angles(quads)
    return _weighted_median(angles) if angles else 0.0


def _page_slope(quads: Sequence[Quad] | None) -> float:
    """Slope of the page's lines of text, in image pixels (y down).

    From the long lines if there are any, or else from at least three short
    ones; otherwise the page is taken to be level.
    """
    angles = _line_angles(quads)
    if not angles:
        angles = _line_angles(quads, min_aspect=1.0)
        if len(angles) < 3:
            return 0.0
    return tan(radians(_weighted_median(angles)))
