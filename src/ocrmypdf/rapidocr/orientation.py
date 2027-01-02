# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Page orientation, from line boxes, the orientation model and recognition."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from PIL import Image

from ocrmypdf.pluginspec import OrientationConfidence
from ocrmypdf.rapidocr.geometry import (
    VERTICAL_ASPECT,
    Quad,
    _as_quad,
    _line_shape,
    _quad_dims,
)

#: Longest side of the page image that lines are found in to judge orientation.
#: It shows which way they run as well as the larger image that text is read
#: from, in less than half the time.
ORIENTATION_MAX_SIDE_LEN = 1280
#: Orientation is judged by recognizing this many of the longest lines both
#: ways up, and needs at least ORIENTATION_MIN_LINES of them.
ORIENTATION_LINES = 10
ORIENTATION_MIN_LINES = 3
#: This many are recognized first, and the others only if that is not clear:
#: if its confidence is less than CLEAR_RECOGNITION.
ORIENTATION_FIRST_LINES = 4
CLEAR_RECOGNITION = 20.0
#: Line crops longer than this many times their thickness are trimmed to
#: their middle, to bound recognition cost.
ORIENTATION_MAX_ASPECT = 25


@dataclass(frozen=True, slots=True)
class OrientationLines:
    """The lines chosen to judge page orientation by.

    Attributes:
        vertical: Whether the page's lines run vertically.
        indices: Indices of the chosen quads, longest first.
        axis_share: The winning axis's share of the line direction vote.
    """

    vertical: bool
    indices: list[int]
    axis_share: float


def select_orientation_lines(
    quads: Sequence[Quad] | None, n: int = ORIENTATION_LINES
) -> OrientationLines | None:
    """Choose the lines to judge page orientation by.

    Boxes vote, weighted by area, on whether lines run horizontally or
    vertically. The longest lines along the winning axis are chosen.

    Returns:
        The chosen lines, or None if there are too few lines to judge.
    """
    if quads is None:
        return None
    votes = {False: 0.0, True: 0.0}
    candidates: dict[bool, list[tuple[float, int]]] = {False: [], True: []}
    for index, raw in enumerate(quads):
        width, height = _quad_dims(_as_quad(raw))
        if width > VERTICAL_ASPECT * height:
            votes[False] += width * height
        elif height > VERTICAL_ASPECT * width:
            votes[True] += width * height
        shape = _line_shape(raw)
        if shape is not None:
            candidates[shape.vertical].append((shape.length, index))
    total = votes[False] + votes[True]
    if total <= 0:
        return None
    vertical = votes[True] > votes[False]
    chosen = sorted(candidates[vertical], reverse=True)[:n]
    if len(chosen) < ORIENTATION_MIN_LINES:
        return None
    return OrientationLines(
        vertical, [index for _length, index in chosen], votes[vertical] / total
    )


@dataclass(frozen=True, slots=True)
class OrientationCrops:
    """A line crop, turned both candidate ways up.

    Attributes:
        upright: Upright if the page orientation is 0 or 90.
        turned: Upright if the page orientation is 180 or 270.
    """

    upright: Any
    turned: Any


def orientation_crops(image: Any, quad: Quad, vertical: bool) -> OrientationCrops:
    """Crop a line from an image array, turned both candidate ways up.

    Horizontal lines are returned as they are and turned over. Vertical lines
    are turned a quarter turn counterclockwise (upright if the line reads
    downward) and clockwise (upright if it reads upward). Long lines are
    trimmed to their middle.

    Returns:
        Both crops, as image arrays.
    """
    import numpy as np

    points = _as_quad(quad)
    height, width = image.shape[:2]
    pad = 2
    left = max(0, int(min(p[0] for p in points)) - pad)
    top = max(0, int(min(p[1] for p in points)) - pad)
    right = min(width, int(max(p[0] for p in points) + 1) + pad)
    bottom = min(height, int(max(p[1] for p in points) + 1) + pad)
    crop = image[top:bottom, left:right]
    h, w = crop.shape[:2]
    if vertical:
        if h > ORIENTATION_MAX_ASPECT * w:
            start = (h - ORIENTATION_MAX_ASPECT * w) // 2
            crop = crop[start : start + ORIENTATION_MAX_ASPECT * w]
        return OrientationCrops(np.rot90(crop, 1), np.rot90(crop, -1))
    if w > ORIENTATION_MAX_ASPECT * h:
        start = (w - ORIENTATION_MAX_ASPECT * h) // 2
        crop = crop[:, start : start + ORIENTATION_MAX_ASPECT * h]
    return OrientationCrops(crop, np.rot90(crop, 2))


def orientation_from_scores(
    vertical: bool, upright: float, turned: float, axis_share: float = 1.0
) -> OrientationConfidence:
    """Decide page orientation from mean recognition scores both ways up.

    Args:
        vertical: Whether the page's lines run vertically.
        upright: Mean recognition score of the line crops assuming the page
            orientation is 0 (horizontal lines) or 90 (vertical lines).
        turned: The same assuming 180 or 270.
        axis_share: The winning axis's share of the line direction vote.

    Absolute scores mean little (text the wrong way up still scores 0.5 to
    0.7), but the difference does. Confidence is 100 times the difference,
    up to 50, so OCRmyPDF's default threshold of 14 needs a margin of 0.14;
    correctly oriented test pages had margins of 0.27 to 0.50. Confidence
    falls to zero as the line direction vote approaches a tie.

    Returns:
        How far the page content is turned clockwise, as Tesseract OSD's
        "Orientation in degrees" reports it (text reading downward is 90),
        and confidence.
    """
    if vertical:
        angle = 90 if upright >= turned else 270
    else:
        angle = 0 if upright >= turned else 180
    axis_factor = min(1.0, max(0.0, (axis_share - 0.5) * 4))
    confidence = min(50.0, 100.0 * abs(upright - turned)) * axis_factor
    return OrientationConfidence(angle=angle, confidence=confidence)


#: The model's classes, in order: how far the page is turned clockwise, as
#: its inference.yml labels them. That is also Tesseract OSD's "Orientation
#: in degrees", which OrientationConfidence.angle follows.
ORIENTATION_MODEL_CLASSES = (0, 90, 180, 270)
#: PaddleClas preprocessing for the model: shorter side resized to 256
#: pixels, then a centred square of 224 pixels, normalised with ImageNet's
#: channel means and standard deviations.
ORIENTATION_RESIZE_SHORT = 256
ORIENTATION_CROP = 224
_IMAGENET_MEAN = (0.485, 0.456, 0.406)
_IMAGENET_STD = (0.229, 0.224, 0.225)


#: The model must give the orientation it names at least this probability;
#: chance among its four classes is 0.25.
MIN_MODEL_PROBABILITY = 0.5
#: Below this probability, a sideways reading is confirmed by recognition.
SURE_MODEL_PROBABILITY = 0.75
#: Line boxes decide whether text runs along the page or across it. The
#: winning direction needs at least this much line length, in multiples of
#: the page's longer side, and this many times the length of the other.
MIN_AXIS_WEIGHT = 1.0
MIN_AXIS_RATIO = 2.0
#: Confidence of a page on which the line boxes and the model fully agree.
MAX_MODEL_CONFIDENCE = 30.0


@dataclass(frozen=True, slots=True)
class ModelOrientation:
    """The page orientation model's answer.

    Attributes:
        angle: How far the page content is turned clockwise (0, 90, 180, 270).
        probability: The probability the model gives that angle.
    """

    angle: int
    probability: float

    @property
    def certainty(self) -> float:
        """The probability, rescaled from chance (0.25) to 1."""
        return _clamp((self.probability - 0.25) / 0.75)


@dataclass(frozen=True, slots=True)
class AxisVotes:
    """Length of the text lines that run along the page, and across it.

    Each is the sum of the lengths of line boxes, in multiples of the page
    image's longer side.
    """

    along: float
    sideways: float


class PageAxis(Enum):
    """Which way a page's text lines run, as their boxes show."""

    ALONG = 'along'
    SIDEWAYS = 'sideways'
    UNCLEAR = 'unclear'


def axis_votes(quads: Sequence[Quad] | None, size: tuple[int, int]) -> AxisVotes:
    """Measure the text lines that run along the page and across it.

    Boxes at least VERTICAL_ASPECT times longer than they are thick vote,
    weighted by their length; a box's shape is measured, not judged, so this
    reliably tells a sideways page from one that is upright or upside down.
    """
    along = sideways = 0.0
    for raw in quads if quads is not None else ():
        width, height = _quad_dims(_as_quad(raw))
        if width >= VERTICAL_ASPECT * height:
            along += width
        elif height >= VERTICAL_ASPECT * width:
            sideways += height
    scale = max(size) or 1
    return AxisVotes(along=along / scale, sideways=sideways / scale)


def page_axis(votes: AxisVotes) -> PageAxis:
    """Decide which way a page's text lines run, if the votes are clear."""
    if votes.sideways >= MIN_AXIS_WEIGHT and (
        votes.sideways >= MIN_AXIS_RATIO * votes.along
    ):
        return PageAxis.SIDEWAYS
    if (
        votes.along >= MIN_AXIS_WEIGHT
        and votes.along >= MIN_AXIS_RATIO * votes.sideways
    ):
        return PageAxis.ALONG
    return PageAxis.UNCLEAR


def _axis_angles(axis: PageAxis) -> tuple[int, ...]:
    if axis is PageAxis.SIDEWAYS:
        return (90, 270)
    if axis is PageAxis.ALONG:
        return (0, 180)
    return ()


def needs_recognition(votes: AxisVotes, direction: ModelOrientation) -> bool:
    """Whether the model's reading must be confirmed by recognition.

    An upside down reading always must be, and a sideways one if the model
    is not sure of it.
    """
    return (
        direction.angle in _axis_angles(page_axis(votes))
        and direction.probability >= MIN_MODEL_PROBABILITY
        and (
            direction.angle == 180
            or (direction.angle != 0 and direction.probability < SURE_MODEL_PROBABILITY)
        )
    )


def _clamp(value: float) -> float:
    return min(1.0, max(0.0, value))


def combine_orientation(
    votes: AxisVotes,
    direction: ModelOrientation,
    recognition: OrientationConfidence | None = None,
) -> OrientationConfidence:
    """Decide page orientation from the line boxes and the orientation model.

    The model reads the whole page at 224 pixels square. Alone, it turns
    upright maps, charts and covers, so it never decides on its own: the
    line boxes say whether the page is sideways, and the model which way.

    - Lines run across the page, and the model says 90 or 270: the page is
      turned that way.
    - Lines run along the page, and the model says 0: the page is upright.
    - Lines run along the page, and the model says 180: the page is upside
      down only if recognition, which compares how well the longest lines
      read either way up, agrees.
    - Anything else, including an unsure model (probability below 0.5) or
      lines that run both ways, is not acted on: confidence is 0.

    Confidence is put on the scale of Tesseract's OSD, so that OCRmyPDF's
    default --rotate-pages-threshold of 14 keeps its meaning. It is 30 times
    two factors: the model's certainty, its probability rescaled from chance
    (0.25) to 1, and the winning direction's share of the line length
    rescaled from a tie (0.5) to 0.75 or more. On text pages the model's
    probability is about 0.92 and nearly all lines run one way, so agreement
    lands at about 27; a probability under 0.6, or lines split 2 to 1, keeps
    it under 14.

    Where recognition was consulted (see :func:`needs_recognition`) and
    agrees, the model's certainty is replaced by recognition's, its own
    confidence over 20, if that is higher. So a sideways page that the model
    is unsure of, such as a dense table of small figures, is still turned
    when recognition agrees. If recognition disagrees, confidence is 0.

    Args:
        votes: Line lengths along the page and across it.
        direction: The orientation model's answer.
        recognition: The recognition comparison, if consulted.

    Returns:
        How far the page content is turned clockwise, and confidence.
    """
    no_decision = OrientationConfidence(angle=0, confidence=0.0)
    axis = page_axis(votes)
    if (
        direction.angle not in _axis_angles(axis)
        or direction.probability < MIN_MODEL_PROBABILITY
    ):
        return no_decision
    certainty = direction.certainty
    if needs_recognition(votes, direction):
        if recognition is None or recognition.angle != direction.angle:
            return no_decision
        certainty = max(certainty, _clamp(recognition.confidence / CLEAR_RECOGNITION))
    share = max(votes.along, votes.sideways) / (votes.along + votes.sideways)
    confidence = MAX_MODEL_CONFIDENCE * certainty * _clamp((share - 0.5) * 4)
    return OrientationConfidence(angle=direction.angle, confidence=confidence)


def orientation_model_input(image: Image.Image) -> Any:
    """Prepare a page image for the orientation model.

    Returns:
        A float32 array of shape (1, 3, 224, 224).
    """
    import numpy as np

    width, height = image.size
    scale = ORIENTATION_RESIZE_SHORT / min(width, height)
    resized = image.resize(
        (max(1, round(width * scale)), max(1, round(height * scale))),
        Image.Resampling.LANCZOS,
        reducing_gap=3.0,
    )
    left = (resized.width - ORIENTATION_CROP) // 2
    top = (resized.height - ORIENTATION_CROP) // 2
    cropped = resized.crop((left, top, left + ORIENTATION_CROP, top + ORIENTATION_CROP))
    pixels = np.asarray(cropped.convert('RGB'), dtype=np.float32) / 255.0
    mean = np.array(_IMAGENET_MEAN, dtype=np.float32)
    std = np.array(_IMAGENET_STD, dtype=np.float32)
    return ((pixels - mean) / std).transpose(2, 0, 1)[None].astype(np.float32)


class DocOrientationModel:
    """The page orientation model, on ONNX Runtime."""

    def __init__(self, model_path: Path | None = None, *, session: Any = None):
        """Load the model from a file, or wrap an existing ONNX session."""
        if session is None:
            import onnxruntime as ort

            session_options = ort.SessionOptions()
            session_options.log_severity_level = 3
            # OCRmyPDF runs one worker per core already
            session_options.intra_op_num_threads = 1
            session_options.inter_op_num_threads = 1
            session = ort.InferenceSession(
                str(model_path), session_options, providers=['CPUExecutionProvider']
            )
        self._session = session
        self._input_name = session.get_inputs()[0].name

    def __call__(self, image: Image.Image) -> ModelOrientation:
        """Classify a page image. The model's output is already softmaxed."""
        import numpy as np

        output = self._session.run(
            None, {self._input_name: orientation_model_input(image)}
        )[0]
        probabilities = np.asarray(output, dtype=np.float64).reshape(-1)
        best = int(np.argmax(probabilities))
        return ModelOrientation(
            angle=ORIENTATION_MODEL_CLASSES[best],
            probability=float(probabilities[best]),
        )
