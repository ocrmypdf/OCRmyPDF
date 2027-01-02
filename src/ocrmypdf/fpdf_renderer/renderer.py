# SPDX-FileCopyrightText: 2025 James R. Barlow
# SPDX-FileCopyrightText: 2026 ItsLimitlezz
# SPDX-License-Identifier: MPL-2.0

"""fpdf2-based PDF renderer for OCR text layers.

This module provides PDF rendering using fpdf2 for creating searchable
OCR text layers.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
from math import atan, copysign, cos, degrees, radians, sin, sqrt
from pathlib import Path
from typing import cast

from fpdf import FPDF
from fpdf.bidi import BidiParagraph
from fpdf.enums import PDFResourceType, TextMode
from fpdf.fonts import TTFFont
from pikepdf import Matrix, Rectangle

from ocrmypdf._scripts import is_cjk, is_unspaced
from ocrmypdf.font import FontManager, MultiFontManager
from ocrmypdf.models.ocr_element import BoundingBox, OcrClass, OcrElement

log = logging.getLogger(__name__)

# A line whose box reaches this far above the OCR engine's own line metrics is
# taken to be stretched by one word reaching into a neighbouring line.
STRETCHED_LINE_RATIO = 1.5

# Tesseract reads sideways text from top to bottom. Text that runs up the page
# is misread, which shows in the mean confidence of its words: about 0.3, while
# text that runs down the page has about 0.95.
MISREAD_CONFIDENCE = 0.6


def _visual_order(text: str) -> str:
    """Reorder a right-to-left word from logical into visual order.

    Text extractors apply the Unicode bidirectional algorithm to recover the
    logical order from glyph positions, so glyphs must be laid out left to
    right in visual order. That is a plain reversal only for words that are
    right-to-left throughout: digits and Latin letters inside a Hebrew or
    Arabic word keep their left-to-right order (issue #1781). No mirroring is
    applied, since brackets are not mirrored in extraction either.
    """
    return BidiParagraph(text=text).get_reordered_string()


def _group_words_into_lines(words: list[OcrElement]) -> list[OcrElement]:
    """Group words that belong to no line into synthetic lines.

    Words are kept in the order the OCR engine gave them, which is their
    reading order. A word starts a new line when its vertical extent overlaps
    the current line's by less than half of the smaller height.

    Args:
        words: Word elements in reading order

    Returns:
        Line elements whose bbox is the union of their words' bboxes.
    """
    groups: list[list[OcrElement]] = []
    top = bottom = 0.0
    for word in words:
        box = word.bbox
        if box is None:
            continue
        if groups:
            overlap = min(bottom, box.bottom) - max(top, box.top)
            smaller = min(bottom - top, box.height)
            if smaller > 0 and overlap >= smaller / 2:
                groups[-1].append(word)
                top, bottom = min(top, box.top), max(bottom, box.bottom)
                continue
        groups.append([word])
        top, bottom = box.top, box.bottom

    lines = []
    for group in groups:
        boxes = [w.bbox for w in group if w.bbox is not None]
        bbox = BoundingBox(
            left=min(b.left for b in boxes),
            top=min(b.top for b in boxes),
            right=max(b.right for b in boxes),
            bottom=max(b.bottom for b in boxes),
        )
        lines.append(OcrElement(ocr_class=OcrClass.LINE, bbox=bbox, children=group))
    return lines


def _words_with_boxes(line: OcrElement) -> list[OcrElement]:
    """List the words of a line that have text and a bounding box."""
    return [
        w
        for w in line.children
        if w.ocr_class == OcrClass.WORD and w.text and w.bbox is not None
    ]


def _word_progress(words: list[OcrElement]) -> tuple[float, float]:
    """Measure how far the words advance on the page, from first to last."""
    first, last = words[0].bbox, words[-1].bbox
    assert first is not None and last is not None
    dx = (last.left + last.right - first.left - first.right) / 2
    dy = (last.top + last.bottom - first.top - first.bottom) / 2
    return dx, dy


def _is_rtl_text(text: str) -> bool:
    """Check if text is right-to-left based on Unicode bidi properties.

    Looks for the first character with a strong directional type
    (R, AL, or L) to determine the text's base direction.
    """
    for char in text:
        bidi = unicodedata.bidirectional(char)
        if bidi in ('R', 'AL'):
            return True
        if bidi == 'L':
            return False
    return False


def transform_point(matrix: Matrix, x: float, y: float) -> tuple[float, float]:
    """Transform a point (x, y) by a matrix.

    Args:
        matrix: pikepdf Matrix to apply
        x: X coordinate
        y: Y coordinate

    Returns:
        Tuple of (transformed_x, transformed_y)
    """
    # Use a degenerate rectangle to transform a single point
    rect = Rectangle(x, y, x, y)
    transformed = matrix.transform(rect)
    return (transformed.llx, transformed.lly)


def transform_box(
    matrix: Matrix, left: float, top: float, right: float, bottom: float
) -> tuple[float, float, float, float]:
    """Transform a bounding box by a matrix.

    Args:
        matrix: pikepdf Matrix to apply
        left: Left edge of box
        top: Top edge of box
        right: Right edge of box
        bottom: Bottom edge of box

    Returns:
        Tuple of (llx, lly, width, height) of the transformed box
    """
    rect = Rectangle(left, top, right, bottom)
    transformed = matrix.transform(rect)
    return (
        transformed.llx,
        transformed.lly,
        transformed.width,
        transformed.height,
    )


@dataclass(frozen=True, slots=True)
class TextRun:
    """Part of a word drawn in one font."""

    font_family: str
    text: str


@dataclass(frozen=True, slots=True)
class WordRenderData:
    """Rendering parameters for a single word on a line."""

    text: str
    x_baseline: float
    # Font runs in drawing order: visual order for right-to-left words
    runs: tuple[TextRun, ...]
    word_tz: float
    is_rtl: bool
    width: float = 0.0  # word length along the baseline, in points
    space_width: float = 0.0  # natural width of a space in the first run's font
    space_after: bool | None = None


@dataclass(slots=True)
class _PlacedWord:
    """Where and how a word of a line is written."""

    start: float  # on the baseline, including a space drawn on the left
    word_tz: float
    runs: list[TextRun]
    word: WordRenderData
    space_on_left: bool


@dataclass
class DebugRenderOptions:
    """Options for debug visualization during rendering.

    When enabled, draws colored lines/shapes to visualize OCR structure.
    """

    render_baseline: bool = False  # Magenta lines along baselines
    render_line_bbox: bool = False  # Blue rectangles around lines
    render_word_bbox: bool = False  # Green rectangles around words


@dataclass(frozen=True, slots=True)
class CoordinateTransform:
    """Manages coordinate transformations for fpdf2 rendering.

    Handles conversion from OCR pixel coordinates (top-left origin) to
    PDF points. fpdf2 uses top-left origin like hOCR, so no Y-flip needed.
    """

    dpi: float
    page_width_px: float
    page_height_px: float

    @property
    def page_width_pt(self) -> float:
        """Page width in PDF points."""
        return self.page_width_px * 72.0 / self.dpi

    @property
    def page_height_pt(self) -> float:
        """Page height in PDF points."""
        return self.page_height_px * 72.0 / self.dpi

    def px_to_pt(self, value: float) -> float:
        """Convert pixels to PDF points."""
        return value * 72.0 / self.dpi

    def bbox_to_pt(self, bbox) -> tuple[float, float, float, float]:
        """Convert BoundingBox from pixels to points."""
        return (
            self.px_to_pt(bbox.left),
            self.px_to_pt(bbox.top),
            self.px_to_pt(bbox.right),
            self.px_to_pt(bbox.bottom),
        )


class Fpdf2PdfRenderer:
    """Renders OcrElement trees to PDF using fpdf2.

    This class provides the core rendering logic for converting OCR output
    into PDF text layers using fpdf2's text drawing capabilities.
    """

    def __init__(
        self,
        page: OcrElement,
        dpi: float,
        multi_font_manager: MultiFontManager,
        invisible_text: bool = True,
        image: Path | None = None,
        debug_render_options: DebugRenderOptions | None = None,
    ):
        """Initialize renderer.

        Args:
            page: Root OcrElement (must be ocr_page)
            dpi: Source image DPI
            multi_font_manager: MultiFontManager instance
            invisible_text: If True, render text as invisible (text mode 3)
            image: Optional path to image to overlay on top of the text layer,
                creating a sandwich PDF (text underneath, image on top)
            debug_render_options: Options for debug visualization

        Raises:
            ValueError: If page is not an ocr_page or lacks a bounding box
        """
        if page.ocr_class != OcrClass.PAGE:
            raise ValueError("Root element must be ocr_page")
        if page.bbox is None:
            raise ValueError("Page must have bounding box")

        self.page = page
        self.dpi = dpi
        self.multi_font_manager = multi_font_manager
        self.invisible_text = invisible_text
        self.image = image
        self.debug_options = debug_render_options or DebugRenderOptions()

        # Setup coordinate transform
        self.coord_transform = CoordinateTransform(
            dpi=dpi,
            page_width_px=page.bbox.width,
            page_height_px=page.bbox.height,
        )

        # Registered fonts: font_path -> fpdf_family_name
        self._registered_fonts: dict[str, str] = {}
        # Track whether we've already logged the info-level suppression message
        self._logged_aspect_ratio_suppression = False

    def render(self, output_path: Path) -> None:
        """Render page to PDF file.

        Args:
            output_path: Output PDF file path
        """
        # Create PDF with custom page size
        pdf = FPDF(
            unit="pt",
            format=(
                self.coord_transform.page_width_pt,
                self.coord_transform.page_height_pt,
            ),
        )
        pdf.set_auto_page_break(auto=False)

        # Shape complex scripts only where their glyphs are seen: shaped text
        # does not extract reliably (see _render_line)
        pdf.set_text_shaping(not self.invisible_text)

        # Disable cell margin to ensure precise text positioning
        # fpdf2's cell() adds c_margin padding by default, which shifts text
        pdf.c_margin = 0

        # Set text mode for invisible text
        if self.invisible_text:
            pdf.text_mode = TextMode.INVISIBLE
        else:
            pdf.text_mode = TextMode.FILL

        # Render content to PDF
        self.render_to_pdf(pdf)

        # Write PDF
        pdf.output(str(output_path))

    def render_to_pdf(self, pdf: FPDF) -> None:
        """Render page content to an existing FPDF instance.

        This method adds a page and renders all content. Used by both
        single-page rendering and multi-page rendering.

        Args:
            pdf: FPDF instance to render into
        """
        # Add page with correct dimensions
        # fpdf2's add_page() stub says format: str, but its docstring and
        # get_page_format() helper confirm a (width, height) tuple is
        # supported too - the annotation on add_page() itself is just wrong.
        pdf.add_page(
            format=cast(
                'str',
                (
                    self.coord_transform.page_width_pt,
                    self.coord_transform.page_height_pt,
                ),
            )
        )

        for line in self._lines_in_page_order():
            self._render_line(pdf, line)

        # Place image on top of text layer (sandwich mode)
        if self.image is not None:
            pdf.image(
                str(self.image),
                x=0,
                y=0,
                w=self.coord_transform.page_width_pt,
                h=self.coord_transform.page_height_pt,
            )

    def _lines_in_page_order(self) -> Iterator[OcrElement]:
        """Yield the page's lines, and its loose words grouped into lines.

        Words that belong to no line, as when the OCR engine reported words
        only, are grouped by row. A line or paragraph between two loose words
        keeps them apart, even if they are in the same row.
        """
        for is_word, children in groupby(
            self.page.children, key=lambda child: child.ocr_class == OcrClass.WORD
        ):
            if is_word:
                words = list(children)
                lines = _group_words_into_lines(words)
                log.debug(
                    "hOCR page has words outside any line; "
                    "rendering %d words as %d lines",
                    len(words),
                    len(lines),
                )
                yield from lines
            else:
                for child in children:
                    yield from child.lines

    def _register_font(self, pdf: FPDF, font_manager: FontManager) -> str:
        """Register font with fpdf2 if not already registered.

        Args:
            pdf: FPDF instance
            font_manager: FontManager containing the font

        Returns:
            Font family name to use with pdf.set_font()
        """
        font_path_str = str(font_manager.font_path)

        if font_path_str not in self._registered_fonts:
            # Use the font filename stem as the family name
            family_name = font_manager.font_path.stem
            pdf.add_font(family=family_name, fname=font_path_str)
            self._registered_fonts[font_path_str] = family_name

        return self._registered_fonts[font_path_str]

    def _render_line(self, pdf: FPDF, line: OcrElement) -> None:
        """Render a line element with baseline support.

        Strategy (following pikepdf reference implementation):
        1. Create a baseline_matrix that transforms from hOCR coordinates to
           a coordinate system aligned with the text baseline
        2. For each word, transform its hOCR bbox using baseline_matrix.inverse()
           to get its position in the baseline coordinate system
        3. Render words along the baseline with horizontal scaling

        Args:
            pdf: FPDF instance
            line: Line OCR element
        """
        if line.bbox is None:
            return

        # Validate line bbox
        if line.bbox.height <= 0:
            log.error(
                "line box is invalid so we cannot render it: box=%s text=%s",
                line.bbox,
                line.text if hasattr(line, 'text') else '',
            )
            return

        # Convert line bbox to PDF points
        line_left_pt = self.coord_transform.px_to_pt(line.bbox.left)
        line_top_pt = self.coord_transform.px_to_pt(line.bbox.top)
        line_right_pt = self.coord_transform.px_to_pt(line.bbox.right)
        line_bottom_pt = self.coord_transform.px_to_pt(line.bbox.bottom)
        # Note: line_width_pt and line_height_pt not needed since we compute
        # dimensions in the un-rotated coordinate system via matrix transform

        # Debug rendering: draw line bbox (in page coordinates)
        if self.debug_options.render_line_bbox:
            self._render_debug_line_bbox(
                pdf, line_left_pt, line_top_pt, line_right_pt, line_bottom_pt
            )

        # Get textangle (rotation of the entire line)
        textangle = line.textangle or 0.0

        # Read baseline early so we can detect rotation from steep slopes.
        # When Tesseract doesn't report textangle for rotated text, the
        # rotation gets encoded as a very steep baseline slope instead.
        slope = 0.0
        intercept_pt = 0.0
        has_meaningful_baseline = False
        if line.baseline is not None:
            slope = line.baseline.slope
            intercept_pt = self.coord_transform.px_to_pt(line.baseline.intercept)
            if abs(slope) < 0.005:
                slope = 0.0
            has_meaningful_baseline = True
        elif line.textangle is None and self._is_legible_vertical_line(pdf, line):
            # The slope of an exactly vertical baseline would be infinite, so
            # Tesseract leaves the baseline out.
            textangle = self._orient_steep_line(-90.0, line)

        # Detect text rotation from steep baseline slope.
        # A slope magnitude > 1.0 corresponds to > 45° from horizontal,
        # which indicates the line is rotated, not merely skewed.
        if textangle == 0.0 and abs(slope) > 1.0:
            textangle = degrees(atan(slope))
            # Tesseract's slopes for rotated lines are noisy: take a line
            # within a couple of degrees of vertical as exactly vertical. A
            # spurious tilt makes the baseline drift across a long column,
            # and text extractors then split words where it drifts.
            if abs(textangle) > 88.0:
                textangle = copysign(90.0, textangle)
            textangle = self._orient_steep_line(textangle, line)
            # The original baseline slope and intercept are not meaningful
            # after extracting rotation; recalculate intercept from font
            # metrics below.
            slope = 0.0
            has_meaningful_baseline = False

        # Build line_size_aabb_matrix: transforms from page coords to un-rotated
        # line coords. The hOCR bbox is the minimum axis-aligned bounding box
        # enclosing the rotated text.
        # Start at top-left corner of line bbox, then rotate by -textangle
        line_size_aabb_matrix = (
            Matrix()
            .translated(line_left_pt, line_top_pt)
            .rotated(-textangle)  # textangle is counter-clockwise per hOCR spec
        )

        # Get the line dimensions in the un-rotated coordinate system
        # Transform line bbox corners to get the un-rotated dimensions
        inv_line_matrix = line_size_aabb_matrix.inverse()
        # The un-rotated line box starts at whichever corner of the page bbox
        # the rotation brings to its top-left; that is the page bbox's
        # top-left corner only when the line is not rotated.
        line_size_left, line_size_top, line_size_width, line_size_height = (
            transform_box(
                inv_line_matrix,
                line_left_pt,
                line_top_pt,
                line_right_pt,
                line_bottom_pt,
            )
        )

        # Get baseline intercept
        if not has_meaningful_baseline:
            # No baseline provided or baseline was used for rotation detection:
            # calculate intercept from font metrics
            default_font_manager = self.multi_font_manager.fonts['NotoSans-Regular']
            ascent, descent, units_per_em = default_font_manager.get_font_metrics()
            ascent_norm = ascent / units_per_em
            descent_norm = descent / units_per_em
            # Baseline intercept based on font metrics
            intercept_pt = (
                -abs(descent_norm)
                * line_size_height
                / (ascent_norm + abs(descent_norm))
            )

        # Calculate font size: height from baseline to top of line. A sloped
        # line's box is the hull of its slanted text, so its top is level with
        # the tops of the glyphs where the baseline is highest: the left end of
        # a falling line, where the intercept is measured, but the right end of
        # a rising one (negative slope, since y increases downward). Measure
        # from the baseline there, or the rise inflates the text.
        font_size = line_size_height + intercept_pt
        if slope < 0.0:
            font_size += slope * line_size_width
        if font_size < 1.0:
            font_size = line_size_height * 0.8

        # The line box is the union of its words' boxes, so one word that reaches
        # into the neighbouring line (a capital touching a descender above)
        # stretches it, and the height above the baseline overstates the text
        # size. The engine's own metrics for the line are not affected: x_size
        # less the descenders is the distance from the baseline to the top of
        # the line's ascenders. Such a stretch roughly doubles the height, while
        # ordinary lines stay within about 1.3x of the metrics (the ascender
        # estimate is a guess on short lines), so only a box well beyond the
        # metrics is treated as stretched. Lines without a usable baseline are
        # left alone: their baseline was placed assuming the text fills the box.
        if (
            has_meaningful_baseline
            and line.x_size is not None
            and line.x_descenders is not None
        ):
            metrics_size = self.coord_transform.px_to_pt(
                line.x_size - line.x_descenders
            )
            if metrics_size >= 1.0 and font_size > STRETCHED_LINE_RATIO * metrics_size:
                font_size = metrics_size

        # poppler's text extractor keeps a line's words together only while
        # each glyph's baseline stays within 0.5pt of its word's start
        # (TextPage::addChar) and every word within 0.5 x the font size of
        # the line's first word (TextPage::coalesce). Before 17.14 the
        # box-derived font size of a sloped line was inflated enough that
        # the second window covered the slope's drift; the metrics cap
        # above (#1778) shrank it, and pdftotext began splitting such
        # lines and printing their right halves first (#1812). The first
        # rule cannot be satisfied by a sloped text layer at all: a word
        # wider than ~30pt already drifts more than 0.5pt at one degree.
        # pdf.js (Firefox) likewise breaks a sloped line wherever it drifts.
        # Snap gentle slopes to horizontal, anchoring the text layer at the
        # line's midpoint: selection highlights sit up to about 0.6 x the
        # font size off the ink at the ends of the line, in exchange for text
        # that extracts in reading order. Steeper slopes keep their rotation,
        # because flattening them would put the ends of the line over its
        # neighbours; poppler may still extract such lines out of order.
        if (
            abs(slope) < 0.03
            and font_size > 0.0
            and abs(slope) * line_size_width <= 1.25 * font_size
        ):
            intercept_pt += slope * (line_size_width / 2.0)
            slope = 0.0
        slope_angle_deg = degrees(atan(slope)) if slope != 0.0 else 0.0

        # Build baseline_matrix: transforms from page coords to baseline coords
        # 1. Start with line_size_aabb_matrix (translates to line corner, rotates)
        # 2. Move to the bottom-left of the un-rotated line box
        # 3. Apply baseline intercept offset
        # 4. Rotate by baseline slope
        baseline_matrix = (
            line_size_aabb_matrix.translated(
                line_size_left, line_size_top + line_size_height
            )  # Move to bottom of line
            .translated(0, intercept_pt)  # Apply baseline intercept
            .rotated(slope_angle_deg)  # Rotate by baseline slope
        )

        # Total rotation for rendering (textangle + slope)
        total_rotation_deg = -textangle + slope_angle_deg

        # Debug rendering: draw baseline
        if self.debug_options.render_baseline:
            # Baseline starts at origin in baseline coords, extends line width
            baseline_start = transform_point(baseline_matrix, 0, 0)
            baseline_end = transform_point(baseline_matrix, line_size_width, 0)
            pdf.set_draw_color(255, 0, 255)  # Magenta
            pdf.set_line_width(0.75)
            pdf.line(
                baseline_start[0], baseline_start[1], baseline_end[0], baseline_end[1]
            )

        # Extract line language for font selection
        line_language = line.language

        # Get inverse of baseline_matrix for transforming word bboxes
        inv_baseline_matrix = baseline_matrix.inverse()

        textangle_rad = radians(textangle)
        line_is_vertical = abs(sin(textangle_rad)) > abs(cos(textangle_rad))

        # Collect words to render
        words: list[OcrElement | None] = [
            w for w in line.children if w.ocr_class == OcrClass.WORD and w.text
        ]

        # Suppress lines where the text aspect ratio is implausible.
        # This catches cases where Tesseract failed to detect rotation
        # entirely (slope=0, no textangle) and produced garbage text in a
        # bounding box whose shape doesn't match the text content at all.
        if not self._check_aspect_ratio_plausible(
            pdf,
            words,
            font_size,
            slope_angle_deg,
            line_size_width,
            line_size_height,
            line_language,
        ):
            return

        word_render_data: list[WordRenderData] = []
        for word in words:
            if word is None or not word.text or word.bbox is None:
                continue

            word_left_pt = self.coord_transform.px_to_pt(word.bbox.left)
            word_top_pt = self.coord_transform.px_to_pt(word.bbox.top)
            word_right_pt = self.coord_transform.px_to_pt(word.bbox.right)
            word_bottom_pt = self.coord_transform.px_to_pt(word.bbox.bottom)
            # Measure the word along the page axis closest to the baseline.
            # For vertical lines the page-x extent is the column thickness,
            # and fitting the word to it would squash the glyphs, leaving
            # gaps that text extractors report as spaces.
            if line_is_vertical:
                word_width_pt = word_bottom_pt - word_top_pt
            else:
                word_width_pt = word_right_pt - word_left_pt

            # Debug rendering: draw word bbox (in page coordinates)
            if self.debug_options.render_word_bbox:
                self._render_debug_word_bbox(
                    pdf, word_left_pt, word_top_pt, word_right_pt, word_bottom_pt
                )

            # Get x position in baseline coordinate system
            box_llx, _, _, _ = transform_box(
                inv_baseline_matrix,
                word_left_pt,
                word_top_pt,
                word_right_pt,
                word_bottom_pt,
            )

            # Invisible text is not shaped: encode_text() maps its characters
            # 1:1 to glyphs, so each glyph extracts as the character it stands
            # for. Shaping draws a cluster of characters with its own set of
            # glyphs, and fpdf2 attaches the text of the whole cluster to the
            # first one. That breaks extraction in three ways:
            #
            # - The other glyphs have no ToUnicode entry, so readers insert
            #   junk or spaces, as in many Indic words.
            # - Ghostscript 10.05 through 10.06 drop entries of more than one
            #   character during PDF/A conversion, so ligatures such as "fi"
            #   vanish (issue #1744).
            # - The bidi algorithm reverses the characters of RTL ligatures,
            #   such as lam-alef (issue #1655).
            #
            # Since the text is invisible, the missing ligatures, conjuncts and
            # joining forms are harmless. RTL words are put in visual order.
            word_is_rtl = self.invisible_text and _is_rtl_text(word.text)
            draw_text = _visual_order(word.text) if word_is_rtl else word.text

            # A word no single font covers is split into runs, one per font,
            # so that all of it has glyphs to highlight (issue #1783).
            runs = tuple(
                TextRun(self._register_font(pdf, font_manager), segment)
                for segment, font_manager in (
                    self.multi_font_manager.select_fonts_for_word(
                        draw_text, line_language
                    )
                )
            )
            natural_width = 0.0
            for run in runs:
                pdf.set_font(run.font_family, size=font_size)
                natural_width += pdf.get_string_width(run.text)
            pdf.set_font(runs[0].font_family, size=font_size)
            space_width = pdf.get_string_width(' ')
            if natural_width > 0 and word_width_pt > 0:
                word_tz = (word_width_pt / natural_width) * 100
            else:
                word_tz = 100.0

            word_render_data.append(
                WordRenderData(
                    text=word.text,
                    x_baseline=box_llx,
                    runs=runs,
                    word_tz=word_tz,
                    is_rtl=word_is_rtl,
                    width=word_width_pt,
                    space_width=space_width,
                    space_after=word.space_after,
                )
            )

        if not word_render_data:
            return

        # Emit single BT block for the entire line using raw PDF operators.
        # This avoids a poppler bug where Tz (horizontal scaling) is not
        # carried across BT/ET boundaries, affecting all poppler-based tools
        # and viewers (Evince, pdftotext, etc.). By keeping all words in a
        # single BT block with relative Td positioning and per-word Tz, we
        # ensure correct inter-word spacing.
        self._emit_line_bt_block(
            pdf,
            word_render_data,
            baseline_matrix,
            font_size,
            total_rotation_deg,
        )

    def _is_legible_vertical_line(self, pdf: FPDF, line: OcrElement) -> bool:
        """Check whether a line without a baseline is vertical and was not misread.

        The words of a vertical line are stacked. A line with a single word is
        vertical if its box is taller than wide although its text is not, which
        leaves short words such as "1." alone.
        """
        words = _words_with_boxes(line)
        scores = [w.confidence for w in words if w.confidence is not None]
        if scores and sum(scores) / len(scores) < MISREAD_CONFIDENCE:
            return False
        if len(words) >= 2:
            dx, dy = _word_progress(words)
            return abs(dy) > abs(dx)
        if not words or line.bbox is None or line.bbox.width >= line.bbox.height:
            return False
        size = 10
        return self._measure_text(pdf, words[0].text, line.language, size) > size

    def _orient_steep_line(self, textangle: float, line: OcrElement) -> float:
        """Choose which way along a steep baseline the line's text reads.

        When Tesseract encodes a rotated or vertical line as a steep baseline
        slope, the slope only fixes the axis of the line: its sign is
        unreliable, so the angle derived from it may point backwards. Text
        rendered backwards puts each word's glyphs in the opposite order to
        the words themselves, scrambling the characters when extracted.

        Words are listed in reading order, so orient the line to make that
        order advance along the baseline. A line with a single word gives no
        such evidence: vertical CJK text reads top to bottom, and anything
        else keeps the angle from the slope.

        Args:
            textangle: Counter-clockwise rotation derived from the slope
            line: The line element

        Returns:
            The rotation, possibly turned by 180 degrees.
        """
        theta = radians(textangle)
        # Baseline direction in page coordinates (y down)
        ux, uy = cos(theta), -sin(theta)
        words = _words_with_boxes(line)
        progress = 0.0
        if len(words) >= 2:
            dx, dy = _word_progress(words)
            progress = dx * ux + dy * uy
            if _is_rtl_text(''.join(w.text or '' for w in words)):
                # Right-to-left words advance against the baseline direction
                progress = -progress
        elif words and self._is_cjk_only(words[0].text or '') and abs(uy) > abs(ux):
            # Vertical CJK: read downward
            progress = uy
        if progress < 0:
            textangle = textangle - 180.0 if textangle > 0 else textangle + 180.0
        return textangle

    def _measure_text(
        self, pdf: FPDF, text: str, language: str | None, font_size: int
    ) -> float:
        """Measure the natural rendered width of a text."""
        width = 0.0
        for segment, font_manager in self.multi_font_manager.select_fonts_for_word(
            text, language
        ):
            pdf.set_font(self._register_font(pdf, font_manager), size=font_size)
            width += pdf.get_string_width(segment)
        return width

    def _check_aspect_ratio_plausible(
        self,
        pdf: FPDF,
        words: list[OcrElement | None],
        font_size: float,
        slope_angle_deg: float,
        line_size_width: float,
        line_size_height: float,
        line_language: str | None,
    ) -> bool:
        """Check whether the line's aspect ratio is plausible for its text.

        Compares the aspect ratio of the OCR bounding box to the aspect ratio
        the text would have if rendered normally (accounting for baseline
        slope). A large mismatch indicates Tesseract misread rotated text
        without detecting the rotation.

        Returns:
            True if plausible (rendering should proceed), False to suppress.
        """
        if line_size_width <= 0 or line_size_height <= 0 or font_size <= 0:
            return True

        # Fast path: most lines are wider than they are tall, which is
        # the normal shape for horizontal text. Only tall-narrow boxes
        # (height > width) need the expensive font measurement check.
        if line_size_width >= line_size_height:
            return True

        line_text = ' '.join(w.text for w in words if w is not None and w.text)
        if not line_text:
            return True

        natural_width = self._measure_text(
            pdf, line_text, line_language, round(font_size)
        )
        if natural_width <= 0:
            return True

        # Compute the AABB the text would occupy considering baseline slope
        theta = radians(abs(slope_angle_deg))
        expected_w = natural_width * cos(theta) + font_size * sin(theta)
        expected_h = natural_width * sin(theta) + font_size * cos(theta)

        if expected_h <= 0:
            return True

        actual_aspect = line_size_width / line_size_height
        expected_aspect = expected_w / expected_h
        ratio = actual_aspect / expected_aspect

        if ratio >= 0.1:
            return True

        # Implausible aspect ratio — suppress this line
        log.debug(
            "Suppressing text with improbable aspect ratio: "
            "actual=%.3f expected=%.3f ratio=%.4f text=%r",
            actual_aspect,
            expected_aspect,
            ratio,
            line_text[:80],
        )
        if not self._logged_aspect_ratio_suppression:
            log.info("Suppressing OCR output text with improbable aspect ratio")
            self._logged_aspect_ratio_suppression = True
        return False

    def _emit_line_bt_block(
        self,
        pdf: FPDF,
        word_render_data: list[WordRenderData],
        baseline_matrix: Matrix,
        font_size: float,
        total_rotation_deg: float,
    ) -> None:
        """Emit a single BT block for the entire line using raw PDF operators.

        Writes all words in a single BT..ET block with relative Td positioning
        and per-word Tz. Infer word breaks from script and position unless the
        engine supplied them. Using one text object works around a Poppler
        bug where Tz is not carried across BT/ET boundaries.

        Args:
            pdf: FPDF instance
            word_render_data: List of WordRenderData, one per word on this line
            baseline_matrix: Transform from baseline coords to page coords
            font_size: Font size in points
            total_rotation_deg: Total rotation angle (textangle + slope)
        """
        page_height = self.coord_transform.page_height_pt

        # Compute baseline direction in PDF coordinates for rotation
        has_rotation = abs(total_rotation_deg) > 0.01
        bx0, by0_fpdf = transform_point(baseline_matrix, 0, 0)
        by0_pdf = page_height - by0_fpdf

        ops: list[str] = []

        if has_rotation:
            # Compute direction vector along the baseline in PDF coordinates
            bx1, by1_fpdf = transform_point(baseline_matrix, 100, 0)
            by1_pdf = page_height - by1_fpdf
            dx = bx1 - bx0
            dy = by1_pdf - by0_pdf
            length = sqrt(dx * dx + dy * dy)
            if length > 0:
                cos_a = dx / length
                sin_a = dy / length
            else:
                cos_a = 1.0
                sin_a = 0.0

            # Save graphics state, apply rotation+translation via cm.
            # The cm maps local coordinates (baseline-aligned, x along text)
            # to PDF page coordinates.
            ops.append('q')
            ops.append(
                f'{cos_a:.6f} {sin_a:.6f} {-sin_a:.6f} {cos_a:.6f} '
                f'{bx0:.2f} {by0_pdf:.2f} cm'
            )

        # Begin text object
        ops.append('BT')

        # Text render mode: 3 = invisible, 0 = fill
        tr = 3 if self.invisible_text else 0
        ops.append(f'{tr} Tr')

        prev_font_family: str | None = None
        prev_start = 0.0

        # Where each word starts on the baseline, its stretch and its text,
        # decided in reading order.
        placed: list[_PlacedWord] = []
        for i, word in enumerate(word_render_data):
            is_last = i == len(word_render_data) - 1

            # Use word_tz (fits word into its hOCR bbox) — Td handles
            # inter-word gaps, so Tz should not stretch to fill them,
            # except between words without a space as described below.
            word_tz = word.word_tz

            # Decide whether the word gets a separating space
            if not is_last:
                next_word = word_render_data[i + 1]
                advance = next_word.x_baseline - word.x_baseline

                both_unspaced = self._is_unspaced(word.text) and self._is_unspaced(
                    next_word.text
                )
                # Without word from the engine, add a space for text extraction
                # unless both are in scripts written without spaces, such as
                # Chinese and Japanese. Words of a right-to-left line advance
                # leftwards, so any change of position marks a word break
                # (issue #1782).
                separated = word.space_after
                if separated is None:
                    separated = advance != 0 and not both_unspaced
                space_on_left = advance < 0
                # How much of the line there is for this word, from the edge
                # where it starts to the edge where the next one does
                room = advance
                if advance < 0:
                    room = word.width - advance - next_word.width
                if word.width > 0 and room > 0:
                    if not separated and (advance > 0 or word.space_after is False):
                        # Stretch the word to meet the next one; otherwise
                        # extractors infer a space from the gap. Word boxes hug
                        # the ink, so punctuation leaves up to about an em of
                        # gap. Wider gaps are left alone, since they probably
                        # separate unrelated text.
                        if room - word.width <= 2 * font_size:
                            word_tz *= room / word.width
                    elif word.space_after:
                        # Condense a word that leaves no room for the space;
                        # otherwise some extractors disregard the space, since
                        # the next word starts where this one ends. Do not
                        # make a word that overlaps the next illegibly thin.
                        needed = word.width + word.space_width * word_tz / 100
                        if needed > room:
                            word_tz *= max(room / needed, 0.5)
            else:
                # Line-final words also need a trailing space, or extractors
                # that skip positional analysis (pdfminer defaults, pypdf)
                # join them to the next line's first word. Tesseract's own
                # PDF renderer does the same. Skip for Chinese and Japanese,
                # which must concatenate across lines without separators, and
                # for whitespace-only words, which need no further separation.
                separated = bool(word.text.strip()) and not self._is_unspaced(word.text)
                # Continue in the direction the line advances
                if i > 0 and word.x_baseline != word_render_data[i - 1].x_baseline:
                    space_on_left = word.x_baseline < word_render_data[i - 1].x_baseline
                else:
                    space_on_left = word.is_rtl

            # The space belongs between this word and the next, which in a
            # right-to-left line is to the left, even of a number or Latin
            # word. There, draw it first, starting the word that much earlier
            # so its glyphs still fill its box rather than overlapping the
            # word to its right.
            space_on_left = separated and space_on_left
            start = word.x_baseline
            if not is_last and advance < 0:
                # The word starts at its right edge, which stays in place
                start += word.width * (1 - word_tz / word.word_tz)
            if space_on_left:
                start -= word.space_width * word_tz / 100

            runs = list(word.runs)
            if space_on_left:
                runs[0] = TextRun(runs[0].font_family, ' ' + runs[0].text)
            elif separated:
                runs[-1] = TextRun(runs[-1].font_family, runs[-1].text + ' ')
            placed.append(_PlacedWord(start, word_tz, runs, word, space_on_left))

        # Write the words from left to right along the baseline, even in a
        # right-to-left line. Text extractors (pdf.js, MuPDF, pypdf) join
        # glyphs into a line only while they move to the right, then apply
        # the bidi algorithm to the line. A step back to the left makes them
        # break the line there, drop the space and join the pieces in visual
        # order. The glyphs of each word are already in visual order.
        if any(word.is_rtl for word in word_render_data):
            placed.sort(key=lambda p: p.start)
            self._fit_gaps_between_words(placed, font_size)
        for i, p in enumerate(placed):
            start, word_tz, runs = p.start, p.word_tz, p.runs
            if i == 0:
                if has_rotation:
                    # In the cm-transformed space, origin is at the baseline start
                    ops.append(f'{start:.2f} 0 Td')
                else:
                    # Direct PDF coordinates
                    page_x, page_y_fpdf = transform_point(baseline_matrix, start, 0)
                    page_y_pdf = page_height - page_y_fpdf
                    ops.append(f'{page_x:.2f} {page_y_pdf:.2f} Td')
            elif has_rotation:
                # In rotated space, advance is purely along x-axis
                ops.append(f'{start - prev_start:.2f} 0 Td')
            else:
                # Non-rotated: compute delta in PDF coordinates
                px_prev, py_prev_f = transform_point(baseline_matrix, prev_start, 0)
                px_curr, py_curr_f = transform_point(baseline_matrix, start, 0)
                dx_pdf = px_curr - px_prev
                # Flip y delta for PDF coordinates (y-up)
                dy_pdf = -(py_curr_f - py_prev_f)
                ops.append(f'{dx_pdf:.2f} {dy_pdf:.2f} Td')
            prev_start = start

            ops.append(f'{word_tz:.2f} Tz')
            for run in runs:
                # Set font if changed
                if run.font_family != prev_font_family:
                    pdf.set_font(run.font_family, size=font_size)
                    # We only ever register fonts via add_font() with a TTF
                    # file (see _register_font), so set_font() always resolves
                    # to a TTFFont, never a built-in CoreFont or leaves it unset.
                    assert pdf.current_font is not None
                    # Register font resource on this page
                    pdf._resource_catalog.add(
                        PDFResourceType.FONT, pdf.current_font.i, pdf.page
                    )
                    ops.append(f'/F{pdf.current_font.i} {pdf.font_size_pt:.2f} Tf')
                    prev_font_family = run.font_family
                ops.append(self._encode_shaped_text(pdf, run.text))

        # End text object
        ops.append('ET')

        if has_rotation:
            ops.append('Q')

        pdf._out('\n'.join(ops))

        # Reset fpdf2's internal stretching tracking so subsequent API calls
        # don't think Tz is still set from our raw operators
        pdf.font_stretching = 100

    @staticmethod
    def _fit_gaps_between_words(placed: list[_PlacedWord], font_size: float) -> None:
        """Make each gap of a line written left to right one that reads as a space.

        pdf.js (Firefox) keeps glyphs in one text item, adding a space where
        there is a gap, only while the gap before each glyph is between 0.102
        and 0.6 times the font size; the space glyphs themselves do not count.
        Otherwise it starts a new item and joins the items in the order they
        are written, which in a right-to-left line reverses the words. Word
        boxes of connected scripts can overlap, and since the font size is
        measured from the baseline to the top of the line, ordinary word gaps
        of scripts with few ascenders, like Hebrew, are often wider than 0.6
        times it. So each word is stretched or shrunk to end 0.15 to 0.5 times
        the font size before the next word, but to no less than half its
        width. Gaps over 1.5 times the font size are left alone: they rather
        separate columns than words.
        """
        min_gap = 0.15 * font_size
        max_gap = 0.5 * font_size
        column_gap = 1.5 * font_size
        for p, q in zip(placed, placed[1:], strict=False):
            width = p.word.width
            if width <= 0:
                continue
            gap = q.word.x_baseline - (p.word.x_baseline + width)
            if gap < min_gap:
                target = q.word.x_baseline - min_gap - p.word.x_baseline
                target = max(target, 0.5 * width)
            elif max_gap < gap <= column_gap:
                target = q.word.x_baseline - max_gap - p.word.x_baseline
            else:
                continue
            p.word_tz *= target / width
            if p.space_on_left:
                p.start = p.word.x_baseline - p.word.space_width * p.word_tz / 100

    def _encode_shaped_text(self, pdf: FPDF, text: str) -> str:
        """Encode text using HarfBuzz text shaping for complex script support.

        Unlike font.encode_text() which maps unicode characters one-by-one to
        glyph IDs, this uses HarfBuzz to handle BiDi reordering, Arabic joining
        forms, Devanagari conjuncts, and other complex script shaping. Falls
        back to encode_text() when text shaping is not enabled, as for
        invisible text.
        """
        font = pdf.current_font
        # We only ever register fonts via add_font() with a TTF file (see
        # _register_font), so current_font is always a TTFFont - never the
        # built-in CoreFont (which lacks shape_text()/escape_text()) or None.
        assert isinstance(font, TTFFont)
        if pdf.text_shaping and pdf.text_shaping.get("use_shaping_engine"):
            # fpdf2 leaves the direction of whatever text it last measured in
            # text_shaping, so clear it and let HarfBuzz judge this text.
            params = {**pdf.text_shaping, 'fragment_direction': None}
            glyphs = font.shape_text(text, pdf.font_size_pt, params)
            if glyphs:
                mapped = "".join(
                    chr(ti["mapped_char"])
                    for ti in glyphs
                    if ti["mapped_char"] is not None
                )
                if mapped:
                    return f"({font.escape_text(mapped)}) Tj"
        return font.encode_text(text)

    def _is_unspaced(self, text: str) -> bool:
        """Check if text is only in scripts that have no spaces between words.

        We should not insert spaces between adjacent words of such text.
        """
        return all(is_unspaced(char) for char in text)

    def _is_cjk_only(self, text: str) -> bool:
        """Check if text contains only CJK characters.

        This includes Korean, which can be set vertically, but is written with
        spaces: see _is_unspaced().

        Args:
            text: Text to check

        Returns:
            True if text contains only CJK characters
        """
        return all(is_cjk(char) for char in text)

    def _render_debug_line_bbox(
        self,
        pdf: FPDF,
        left: float,
        top: float,
        right: float,
        bottom: float,
    ) -> None:
        """Draw a blue box around the line bbox."""
        pdf.set_draw_color(0, 0, 255)  # Blue
        pdf.set_line_width(0.5)
        pdf.rect(left, top, right - left, bottom - top)

    def _render_debug_baseline(
        self,
        pdf: FPDF,
        x: float,
        y: float,
        width: float,
        rotation_deg: float,
    ) -> None:
        """Draw a magenta line along the baseline."""
        pdf.set_draw_color(255, 0, 255)  # Magenta
        pdf.set_line_width(0.75)

        if abs(rotation_deg) > 0.1:
            with pdf.rotation(rotation_deg, x=x, y=y):
                pdf.line(x, y, x + width, y)
        else:
            pdf.line(x, y, x + width, y)

    def _render_debug_word_bbox(
        self,
        pdf: FPDF,
        left: float,
        top: float,
        right: float,
        bottom: float,
    ) -> None:
        """Draw a green box around the word bbox."""
        pdf.set_draw_color(0, 255, 0)  # Green
        pdf.set_line_width(0.3)
        pdf.rect(left, top, right - left, bottom - top)


class Fpdf2MultiPageRenderer:
    """Renders multiple OcrElement pages into a single PDF.

    This class handles multi-page documents by delegating to Fpdf2PdfRenderer
    for each page while sharing a single FPDF instance and font registration.
    """

    def __init__(
        self,
        pages_data: list[tuple[int, OcrElement, float]],
        multi_font_manager: MultiFontManager,
        invisible_text: bool = True,
        debug_render_options: DebugRenderOptions | None = None,
    ):
        """Initialize multi-page renderer.

        Args:
            pages_data: List of (pageno, ocr_tree, dpi) tuples
            multi_font_manager: Shared multi-font manager for all pages
            invisible_text: Whether to render invisible text
            debug_render_options: Options for debug visualization
        """
        self.pages_data = pages_data
        self.multi_font_manager = multi_font_manager
        self.invisible_text = invisible_text
        self.debug_options = debug_render_options or DebugRenderOptions()

    def render(self, output_path: Path) -> None:
        """Render all pages to a single multi-page PDF.

        Args:
            output_path: Output PDF file path
        """
        if not self.pages_data:
            raise ValueError("No pages to render")

        # Create PDF (page size will be set per-page)
        pdf = FPDF(unit="pt")
        pdf.set_auto_page_break(auto=False)
        pdf.set_text_shaping(not self.invisible_text)

        # Disable cell margin to ensure precise text positioning
        # fpdf2's cell() adds c_margin padding by default, which shifts text
        pdf.c_margin = 0

        # Set text mode for invisible text
        if self.invisible_text:
            pdf.text_mode = TextMode.INVISIBLE
        else:
            pdf.text_mode = TextMode.FILL

        # Shared font registration across all pages
        shared_registered_fonts: dict[str, str] = {}

        # Render each page using Fpdf2PdfRenderer
        for _pageno, page, dpi in self.pages_data:
            if page.bbox is None:
                continue

            # Create a renderer for this page
            page_renderer = Fpdf2PdfRenderer(
                page=page,
                dpi=dpi,
                multi_font_manager=self.multi_font_manager,
                invisible_text=self.invisible_text,
                debug_render_options=self.debug_options,
            )

            # Share font registration to avoid re-registering fonts
            page_renderer._registered_fonts = shared_registered_fonts

            # Render page content to the shared PDF
            page_renderer.render_to_pdf(pdf)

        # Write PDF
        pdf.output(str(output_path))
