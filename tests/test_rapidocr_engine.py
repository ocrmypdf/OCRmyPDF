# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for the RapidOCR engine plugin.

Most tests feed canned RapidOCR output to the conversion functions and need no
model. Tests that run the models are skipped when rapidocr is not installed.
"""

from __future__ import annotations

import importlib.util
import itertools
import re
import subprocess
import sys
import threading
from math import atan2, cos, degrees, radians, sin, tan
from pathlib import Path

import pytest

from ocrmypdf._exec import tesseract
from ocrmypdf.builtin_plugins import rapidocr_ocr
from ocrmypdf.builtin_plugins.tesseract_ocr import TesseractOcrEngine
from ocrmypdf.exceptions import BadArgsError, MissingDependencyError
from ocrmypdf.hocrtransform import BoundingBox, HocrParser, OcrClass
from ocrmypdf.pluginspec import OrientationConfidence
from ocrmypdf.rapidocr import engine as rapidocr_engine
from ocrmypdf.rapidocr import models as rapidocr_models
from ocrmypdf.rapidocr import orientation as rapidocr_orientation
from ocrmypdf.rapidocr.geometry import estimate_skew_angle
from ocrmypdf.rapidocr.languages import RecModel, rec_model_for_languages
from ocrmypdf.rapidocr.layout import rapidocr_to_ocr_tree
from ocrmypdf.rapidocr.orientation import (
    orientation_crops,
    orientation_from_scores,
    select_orientation_lines,
)
from ocrmypdf.rapidocr.output import ocr_tree_to_hocr, ocr_tree_to_text

from .conftest import have_poppler_pdftotext

have_rapidocr = importlib.util.find_spec('rapidocr') is not None
needs_rapidocr = pytest.mark.skipif(not have_rapidocr, reason="rapidocr not installed")


def _use_engine(monkeypatch, engine):
    """Have the plugin use a stand-in for its RapidOCR instance."""
    monkeypatch.setattr(rapidocr_ocr, '_engine_for', lambda options: engine)
    monkeypatch.setattr(rapidocr_engine, '_get_engine', lambda config: engine)


def rect(left, top, right, bottom):
    """A quad, clockwise from top-left, for an axis-aligned rectangle."""
    return [[left, top], [right, top], [right, bottom], [left, bottom]]


def rotated_quad(cx, cy, length, height, angle_deg):
    """A quad for a line centred on (cx, cy) whose baseline descends by angle_deg.

    Image coordinates: y increases downward, so a positive angle means the
    line runs downhill to the right.
    """
    a = radians(angle_deg)
    ux, uy = cos(a), sin(a)  # along the line
    vx, vy = -sin(a), cos(a)  # down, perpendicular to the line
    hl, hh = length / 2, height / 2
    return [
        [cx - hl * ux - hh * vx, cy - hl * uy - hh * vy],  # TL
        [cx + hl * ux - hh * vx, cy + hl * uy - hh * vy],  # TR
        [cx + hl * ux + hh * vx, cy + hl * uy + hh * vy],  # BR
        [cx - hl * ux + hh * vx, cy - hl * uy + hh * vy],  # BL
    ]


def convert(boxes, txts, word_results=None, *, language='eng', image=None):
    scores = tuple(0.9 for _ in txts)
    return rapidocr_to_ocr_tree(
        boxes,
        txts,
        scores,
        word_results,
        width=2550,
        height=3300,
        dpi=300,
        language=language,
        image=image,
    )


def ink_page(lines, slope=0.0, descenders=True):
    """A white page with a dark band for each (left, right, top, baseline).

    Each band is inked in two of every three columns from top to baseline,
    like capitals and x-height letters, with sparse descenders below the
    baseline.
    """
    import numpy as np

    image = np.full((3300, 2550), 255, dtype=np.uint8)
    for left, right, top, baseline in lines:
        for x in range(left, right):
            dy = round(slope * (x - left))
            if x % 3:
                image[top + dy : baseline + dy, x] = 0
            if descenders and x % 10 == 0:
                image[baseline + dy : baseline + dy + 8, x] = 0
    return image


HORIZONTAL_BOXES = [
    rect(343.6, 374.2, 2194.7, 422.5),
    rect(343.6, 424.1, 1997.2, 472.4),
]
HORIZONTAL_TXTS = ("The LinnSequencer is", "extremely powerful")
HORIZONTAL_WORDS = (
    (
        ('The', 0.99, rect(354, 374, 411, 422)),
        ('LinnSequencer', 0.99, rect(426, 374, 676, 422)),
        ('is', 0.99, rect(683, 374, 716, 422)),
    ),
    (
        ('extremely', 0.99, rect(346, 424, 508, 472)),
        ('powerful', 0.99, rect(523, 424, 685, 472)),
    ),
)


class TestConversion:
    def test_page(self):
        page = convert(HORIZONTAL_BOXES, HORIZONTAL_TXTS, HORIZONTAL_WORDS)
        assert page.ocr_class == OcrClass.PAGE
        assert page.dpi == 300
        assert (page.bbox.right, page.bbox.bottom) == (2550, 3300)

    def test_horizontal_lines(self):
        page = convert(HORIZONTAL_BOXES, HORIZONTAL_TXTS, HORIZONTAL_WORDS)
        lines = page.lines
        assert len(lines) == 2
        line = lines[0]
        assert line.bbox.left == pytest.approx(343.6)
        assert line.bbox.bottom == pytest.approx(422.5)
        assert line.textangle is None
        assert line.baseline.slope == pytest.approx(0.0)
        # The detection box is padded around the glyphs, so the baseline sits
        # a little above its bottom edge (hOCR intercepts are negative).
        assert -0.4 * line.bbox.height < line.baseline.intercept < 0
        assert line.poly == [tuple(p) for p in HORIZONTAL_BOXES[0]]
        assert line.language == 'eng'
        assert line.confidence == pytest.approx(0.9)
        assert [w.text for w in line.words] == ['The', 'LinnSequencer', 'is']
        assert line.words[1].bbox.left == 426
        assert line.words[1].confidence == pytest.approx(0.99)

    def test_every_line_is_inside_a_paragraph(self):
        # The renderer only draws lines directly under a paragraph once any
        # paragraph exists.
        page = convert(HORIZONTAL_BOXES, HORIZONTAL_TXTS, HORIZONTAL_WORDS)
        assert all(child.ocr_class == OcrClass.PARAGRAPH for child in page.children)
        assert sum(len(p.children) for p in page.paragraphs) == 2

    def test_adjacent_lines_share_a_paragraph(self):
        page = convert(HORIZONTAL_BOXES, HORIZONTAL_TXTS, HORIZONTAL_WORDS)
        assert len(page.paragraphs) == 1

    def test_two_columns_become_separate_paragraphs_in_column_order(self):
        # RapidOCR sorts lines by y then x, interleaving the lines of two
        # columns. Paragraphs follow each column.
        boxes = [
            rect(100, 100, 1000, 140),
            rect(1300, 100, 2200, 140),
            rect(100, 150, 1000, 190),
            rect(1300, 150, 2200, 190),
        ]
        txts = ('left one', 'right one', 'left two', 'right two')
        page = convert(boxes, txts)
        assert [
            [ln.get_text_recursive() for ln in p.children] for p in page.paragraphs
        ] == [
            ['left one', 'left two'],
            ['right one', 'right two'],
        ]
        assert ocr_tree_to_text(page) == "left one\nleft two\n\nright one\nright two\n"

    def test_overlapping_detection_boxes_stay_in_order(self):
        # Detection boxes are padded and can overlap the line above by more
        # than half their height. Measured on a 300 dpi Russian page.
        boxes = [
            rect(227, 699, 2324, 775),
            rect(222, 742, 2323, 830),
            rect(224, 790, 2311, 878),
            rect(224, 883, 2319, 961),
        ]
        txts = ('one', 'two', 'three', 'four')
        page = convert(boxes, txts)
        assert ocr_tree_to_text(page) == "one\ntwo\nthree\nfour\n"

    @staticmethod
    def table(top, rows=5, cols=6):
        boxes, txts = [], []
        for r in range(rows):
            for c in range(cols):
                left, y = 100 + 300 * c, top + 50 * r
                boxes.append(rect(left, y, left + 150, y + 42))
                txts.append(f'r{r}c{c}')
        return boxes, txts

    def test_table_reads_row_by_row(self):
        boxes, txts = self.table(100)
        page = convert(boxes, txts)
        # One line per cell in the text layer, grouped by row
        assert len(page.lines) == 30
        assert len(page.paragraphs) == 5
        expected = ''.join(
            ' '.join(f'r{r}c{c}' for c in range(6)) + '\n' for r in range(5)
        )
        assert ocr_tree_to_text(page) == expected

    def test_table_rows_in_order_when_lines_arrive_shuffled(self):
        boxes, txts = self.table(100)
        order = sorted(range(30), key=lambda i: (i % 6, i // 6))  # by column
        page = convert([boxes[i] for i in order], tuple(txts[i] for i in order))
        assert ocr_tree_to_text(page).splitlines()[1] == 'r1c0 r1c1 r1c2 r1c3 r1c4 r1c5'

    def test_header_above_table(self):
        header = [rect(100, 100, 1700, 142), rect(100, 150, 1500, 192)]
        caption = [rect(100, 250, 1200, 292)]  # left-aligned with column 0
        boxes, txts = self.table(300)
        page = convert(
            header + caption + boxes,
            ('header one', 'header two', 'Description of the samples', *txts),
        )
        lines = ocr_tree_to_text(page).split('\n')
        assert lines[:4] == [
            'header one',
            'header two',
            '',
            'Description of the samples',
        ]
        assert lines[4] == 'r0c0 r0c1 r0c2 r0c3 r0c4 r0c5'
        assert lines[8] == 'r4c0 r4c1 r4c2 r4c3 r4c4 r4c5'

    def test_two_column_prose_with_short_last_lines(self):
        boxes = []
        txts = []
        for n in range(4):
            boxes.append(rect(100, 100 + 50 * n, 1000 if n < 3 else 300, 142 + 50 * n))
            txts.append(f'left {n}')
            boxes.append(rect(1300, 100 + 50 * n, 2200, 142 + 50 * n))
            txts.append(f'right {n}')
        boxes.append(rect(1300, 300, 1500, 342))
        txts.append('right end')
        page = convert(boxes, tuple(txts))
        assert ocr_tree_to_text(page) == (
            "left 0\nleft 1\nleft 2\nleft 3\n\n"
            "right 0\nright 1\nright 2\nright 3\nright end\n"
        )

    def test_two_column_prose_with_paragraph_gaps(self):
        # Paragraphs in the two columns end at about the same height; the
        # columns must still be read one after the other.
        def paragraph(name, left, top, n):
            return [
                (rect(left, top + 50 * i, left + 900, top + 42 + 50 * i), f'{name}{i}')
                for i in range(n)
            ]

        lines = (
            paragraph('a', 100, 100, 3)
            + paragraph('b', 100, 300, 3)
            + paragraph('c', 1300, 100, 3)
            + paragraph('d', 1300, 300, 4)
        )
        lines.sort(key=lambda item: (item[0][0][1], item[0][0][0]))
        page = convert([b for b, _ in lines], tuple(t for _, t in lines))
        assert ocr_tree_to_text(page) == (
            "a0\na1\na2\n\nb0\nb1\nb2\n\nc0\nc1\nc2\n\nd0\nd1\nd2\nd3\n"
        )

    def test_table_with_a_wide_column(self):
        # Long descriptions stack like prose, but their neighbours on each row
        # are table cells, so the table is still read by rows.
        boxes, txts = [], []
        for r in range(5):
            y = 100 + 50 * r
            for left, right, text in (
                (100, 250, f'code{r}'),
                (300, 1300, f'description number {r}'),
                (1400, 1480, f'{r}'),
                (1600, 1750, f'{r}.00'),
            ):
                boxes.append(rect(left, y, right, y + 42))
                txts.append(text)
        page = convert(boxes, tuple(txts))
        assert ocr_tree_to_text(page).splitlines() == [
            f'code{r} description number {r} {r} {r}.00' for r in range(5)
        ]

    def test_paragraph_beside_key_value_pairs(self):
        boxes = [rect(100, 100 + 50 * i, 1000, 142 + 50 * i) for i in range(4)] + [
            rect(1300, 100, 1500, 142),
            rect(1700, 100, 1900, 142),
            rect(1300, 150, 1500, 192),
            rect(1700, 150, 1900, 192),
        ]
        txts = ('p0', 'p1', 'p2', 'p3', 'Date', '14/03', 'Due', '13/04')
        page = convert(boxes, txts)
        assert ocr_tree_to_text(page) == "p0\np1\np2\np3\n\nDate 14/03\nDue 13/04\n"

    def test_skewed_line_baseline(self):
        quad = rotated_quad(1200, 1000, 1800, 50, 2.0)
        page = convert([quad], ("skewed text line",))
        (line,) = page.lines
        assert line.baseline.slope == pytest.approx(0.0349, abs=1e-3)
        # The baseline (y = slope * (x - left) + bottom + intercept) runs
        # parallel to the quad's bottom edge, a quarter of its height above it.
        bl, br = quad[3], quad[2]
        for x, y_edge in (bl, br):
            y = line.baseline.slope * (x - line.bbox.left)
            y += line.bbox.bottom + line.baseline.intercept
            assert y_edge - 0.3 * 50 < y < y_edge
        assert line.bbox.height > 50 + 1800 * sin(radians(2.0)) - 1

    def test_short_line_takes_page_slope(self):
        # Three letters' box tilts by a pixel error at its corners; the page's
        # long lines show it is level.
        boxes = [
            rect(100, 500, 2000, 550),
            rect(100, 560, 2000, 610),
            [[100, 100], [180, 93], [180, 143], [100, 150]],
        ]
        page = convert(boxes, ("a long line of prose", "and another", "ppm"))
        short = page.lines[-1] if page.lines[-1].text == 'ppm' else page.lines[0]
        assert short.text == 'ppm'
        assert short.baseline.slope == 0.0
        # Anchored at the middle of the quad's bottom edge
        baseline = short.bbox.bottom + short.baseline.intercept
        assert baseline == pytest.approx(146.5 - 0.25 * 50, abs=1)

    def test_heading_keeps_its_own_slope(self):
        # A heading in large type is short for its height, but long enough
        # for its box to show its slope, which can differ from the body's
        boxes = [rotated_quad(1200, 1000 + 60 * i, 1800, 50, 2.6) for i in range(3)]
        boxes.append(rotated_quad(1200, 300, 600, 100, 2.1))
        page = convert(boxes, ("prose", "more prose", "and more", "A Heading"))
        (heading,) = [line for line in page.lines if line.text == 'A Heading']
        assert heading.baseline.slope == pytest.approx(tan(radians(2.1)), abs=1e-3)

    def test_short_lines_alone_take_their_median_slope(self):
        boxes = [
            rotated_quad(200 + 300 * i, 300, 120, 40, angle)
            for i, angle in enumerate((1.0, 1.2, 0.8, 5.0))
        ]
        page = convert(boxes, ("aa", "bb", "cc", "dd"))
        for line in page.lines:
            assert line.baseline.slope == pytest.approx(tan(radians(1.0)), abs=2e-3)

    def test_single_narrow_character_is_horizontal(self):
        # A lone '1' in a table cell is taller than wide, but one character
        # does not show which way its line runs
        page = convert(
            [rect(100, 100, 126, 140), rect(100, 300, 126, 500)], ('1', 'ab')
        )
        one, vertical = page.lines
        assert one.textangle is None
        assert one.baseline is not None
        assert vertical.textangle == 270

    def test_short_line_keeps_a_steep_slope(self):
        # A stamp or slanted label well off the page's slope keeps its own
        boxes = [rect(100, 500, 2000, 550), rotated_quad(400, 200, 200, 40, 20.0)]
        page = convert(boxes, ("a long line of prose", "stamp"))
        (stamp,) = [line for line in page.lines if line.text == 'stamp']
        assert stamp.baseline.slope == pytest.approx(tan(radians(20.0)), abs=1e-2)

    def test_rising_line_baseline(self):
        quad = rotated_quad(1200, 1000, 1800, 50, -2.0)
        page = convert([quad], ("rising text line",))
        (line,) = page.lines
        assert line.baseline.slope == pytest.approx(-0.0349, abs=1e-3)
        x, y_edge = quad[3]
        y = line.baseline.slope * (x - line.bbox.left)
        y += line.bbox.bottom + line.baseline.intercept
        assert y_edge - 0.3 * 50 < y < y_edge

    def test_line_metrics_estimated_from_detection_box(self):
        # 48 pixels thick: the text is about three quarters of that, with
        # descenders a fifth of the text
        page = convert(HORIZONTAL_BOXES, HORIZONTAL_TXTS, HORIZONTAL_WORDS)
        line = page.lines[0]
        assert line.x_size == pytest.approx(0.75 * 48.3)
        assert line.x_descenders == pytest.approx(0.15 * 48.3)

    def test_vertical_line_has_no_line_metrics(self):
        page = convert([rect(400, 840, 450, 1600)], ("one two three",))
        (line,) = page.lines
        assert line.x_size is None
        assert line.x_descenders is None

    def test_vertical_line_reads_downward(self):
        boxes = [rect(1488, 304, 1556, 970)]
        words = (
            (
                ('这', 1.0, rect(1487, 314, 1555, 369)),
                ('是', 1.0, rect(1487, 369, 1555, 424)),
            ),
        )
        page = convert(boxes, ("这是",), words, language='chi_sim')
        (line,) = page.lines
        assert line.textangle == 270
        assert [w.text for w in line.words] == ['这', '是']
        assert line.language == 'chi_sim'

    def test_cjk_per_character_words(self):
        boxes = [rect(95, 108, 777, 167)]
        words = (
            (
                ('我', 1.0, rect(107, 108, 148, 168)),
                ('们', 1.0, rect(148, 108, 189, 168)),
                ('可', 1.0, rect(195, 108, 238, 168)),
            ),
        )
        page = convert(boxes, ("我们可",), words, language='chi_sim')
        (line,) = page.lines
        assert [w.text for w in line.words] == ['我', '们', '可']
        assert line.textangle is None
        assert ocr_tree_to_text(page) == "我们可\n"

    def test_divided_word_is_joined(self):
        # RapidOCR ends a word where the next character is far away, as after
        # the wide 'm' of this bold heading.
        boxes = [rect(124, 229, 427, 256)]
        words = (
            (
                ('1.', 1.0, rect(128, 229, 156, 256)),
                ('Calibration', 1.0, rect(164, 229, 323, 256)),
                ('m', 0.5, rect(340, 229, 355, 256)),
                ('odel', 1.0, rect(367, 229, 427, 256)),
            ),
        )
        page = convert(boxes, ("1. Calibration model",), words)
        *_, model = page.lines[0].words
        assert [w.text for w in page.lines[0].words] == ['1.', 'Calibration', 'model']
        assert (model.bbox.left, model.bbox.right) == (340, 427)
        # The mean of its characters' scores
        assert model.confidence == pytest.approx(0.9)

    def test_words_in_cjk_line_are_joined(self):
        # RapidOCR returns each character of a line with CJK as a word
        text = '使用 Python 3.12 编写'
        left = [150, 182, 234, 256, 277, 298, 319, 340, 368, 392, 408, 429, 470, 504]
        right = [178, 212, 256, 277, 298, 319, 340, 364, 392, 408, 429, 456, 498, 532]
        words = (
            tuple(
                (char, 1.0, rect(x0, 146, x1, 196))
                for char, x0, x1 in zip(text.replace(' ', ''), left, right, strict=True)
            ),
        )
        page = convert([rect(135, 146, 759, 196)], (text,), words, language='chi_sim')
        line = page.lines[0].words
        assert [w.text for w in line] == ['使', '用', 'Python', '3.12', '编', '写']
        assert line[2].bbox.left == 234
        assert line[2].bbox.right == 355.5  # leaves room for the space after it
        assert (line[3].bbox.left, line[3].bbox.right) == (368, 456)

    def test_korean_syllables_are_joined(self):
        # RapidOCR returns each syllable as a word, but Korean has spaces
        text = '오늘 날씨가'
        words = (
            tuple(
                (char, 1.0, rect(x, 100, x + 40, 150))
                for char, x in zip('오늘날씨가', [100, 145, 210, 255, 300], strict=True)
            ),
        )
        page = convert([rect(100, 100, 340, 150)], (text,), words, language='kor')
        today, weather = page.lines[0].words
        assert (today.text, weather.text) == ('오늘', '날씨가')
        assert (weather.bbox.left, weather.bbox.right) == (210, 340)

    def test_korean_is_joined_to_hanja_and_wide_punctuation(self):
        text = '「서울」 大韓민국'
        chars = text.replace(' ', '')
        words = (
            tuple(
                (char, 1.0, rect(100 + 50 * n, 100, 140 + 50 * n, 150))
                for n, char in enumerate(chars)
            ),
        )
        page = convert([rect(100, 100, 490, 150)], (text,), words, language='kor')
        # Characters of scripts without spaces stay divided from each other
        assert [w.text for w in page.lines[0].words] == ['「서울」', '大', '韓민국']

    def test_spaces_around_cjk_are_kept(self):
        text = '地图 地图Python 3.12'
        pieces = ['地', '图', '地', '图', 'Python', '3.12']
        words = (
            tuple(
                (piece, 1.0, rect(100 + 90 * n, 100, 180 + 90 * n, 150))
                for n, piece in enumerate(pieces)
            ),
        )
        page = convert([rect(100, 100, 630, 150)], (text,), words, language='chi_sim')
        line = page.lines[0].words
        assert [w.text for w in line] == pieces
        # Between words of other scripts, the renderer's rules suffice
        assert [w.space_after for w in line] == [False, True, False, False, None, None]

    def test_spaces_around_cjk_are_kept_without_word_boxes(self):
        page = convert([rect(100, 100, 600, 150)], ('地图 地图 a b',))
        assert [w.space_after for w in page.lines[0].words] == [True, True, None, None]

    def test_divided_word_is_joined_in_vertical_line(self):
        words = (
            (
                ('sum', 1.0, rect(400, 850, 450, 1000)),
                ('mary', 1.0, rect(400, 1010, 450, 1200)),
                ('two', 1.0, rect(400, 1250, 450, 1400)),
            ),
        )
        page = convert([rect(400, 840, 450, 1600)], ("summary two",), words)
        summary, two = page.lines[0].words
        assert (summary.text, two.text) == ('summary', 'two')
        assert (summary.bbox.top, summary.bbox.bottom) == (850, 1200)

    def test_right_to_left_words(self):
        # RapidOCR returns words as seen on the page: from left to right, and
        # spelled backwards. The last of these is also divided.
        text = 'رقم 2026 السلام'
        words = (
            (
                ('مالسلا'[:3], 1.0, rect(140, 110, 200, 169)),
                ('مالسلا'[3:], 1.0, rect(210, 110, 260, 169)),
                ('2026', 1.0, rect(300, 110, 400, 169)),
                ('مقر', 1.0, rect(440, 110, 549, 169)),
            ),
        )
        page = convert([rect(135, 110, 554, 169)], (text,), words, language='ara')
        line = page.lines[0].words
        assert [w.text for w in line] == text.split()
        assert [(w.bbox.left, w.bbox.right) for w in line] == [
            (440, 549),
            (300, 400),
            (140, 260),
        ]

    @pytest.mark.parametrize(
        'texts', [['one'], ['one', 'twothree'], ['one', '', 'two']]
    )
    def test_word_results_that_do_not_fit_the_text(self, texts):
        words = (
            tuple(
                (word, 1.0, rect(100 + 200 * n, 100, 250 + 200 * n, 150))
                for n, word in enumerate(texts)
            ),
        )
        page = convert([rect(100, 100, 700, 150)], ("one two three",), words)
        assert [w.text for w in page.lines[0].words] == [t for t in texts if t]

    def test_abutting_words_are_separated(self):
        # RapidOCR's word boxes divide the line between its words, so
        # neighbours can touch. The renderer appends a space to each word;
        # unless the boxes leave room for it, extractors join the words.
        boxes = [rect(343, 479, 1000, 529)]
        words = (
            (
                ('is', 0.99, rect(595, 479, 635, 529)),
                ('similar', 0.99, rect(636, 479, 776, 529)),
                ('to', 0.99, rect(800, 479, 840, 529)),
            ),
        )
        page = convert(boxes, ("is similar to",), words)
        is_, similar, to = page.lines[0].words
        assert similar.bbox.left - is_.bbox.right >= 0.2 * 50
        assert is_.bbox.left == 595
        assert similar.bbox.left == 636
        # Words already apart are left alone
        assert similar.bbox.right == 776

    def test_abutting_cjk_characters_are_not_separated(self):
        boxes = [rect(95, 108, 777, 167)]
        words = (
            (
                ('我', 1.0, rect(107, 108, 148, 168)),
                ('们', 1.0, rect(148, 108, 189, 168)),
            ),
        )
        page = convert(boxes, ("我们",), words, language='chi_sim')
        assert page.lines[0].words[0].bbox.right == 148

    def test_empty_page(self):
        page = convert(None, ())
        assert page.children == []
        assert page.bbox.right == 2550
        assert ocr_tree_to_text(page) == ""

    def test_missing_word_results_split_on_spaces(self):
        boxes = [rect(100, 100, 1100, 150)]
        page = convert(boxes, ("aaaa bbbbb",), None)
        (line,) = page.lines
        first, second = line.words
        assert (first.text, second.text) == ('aaaa', 'bbbbb')
        assert first.bbox.left == pytest.approx(100)
        assert second.bbox.right == pytest.approx(1100)
        assert first.bbox.right < second.bbox.left
        # Widths are proportional to character counts
        assert first.bbox.width / second.bbox.width == pytest.approx(4 / 5)

    def test_missing_word_results_for_one_line_keeps_others_aligned(self):
        # RapidOCR drops lines without word boxes from word_results, so it
        # can be shorter than txts.
        page = convert(HORIZONTAL_BOXES, HORIZONTAL_TXTS, (HORIZONTAL_WORDS[1],))
        first, second = page.lines
        assert [w.text for w in first.words] == ['The', 'LinnSequencer', 'is']
        assert first.words[0].bbox.left == pytest.approx(343.6)  # estimated
        assert second.words[0].bbox.left == 346  # from RapidOCR

    def test_boxes_clamped_to_page(self):
        page = convert([rect(-5, -3, 2560, 40)], ("edge",))
        (line,) = page.lines
        assert line.bbox.left == 0 and line.bbox.top == 0
        assert line.bbox.right == 2550


class TestInkMetrics:
    """Line metrics are measured from the ink inside the padded box."""

    def test_flat_line(self):
        image = ink_page([(110, 1090, 112, 140)])
        page = convert([rect(100, 100, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)
        baseline = line.bbox.bottom + line.baseline.intercept
        assert baseline == pytest.approx(140, abs=1)
        assert line.x_size == pytest.approx(36, abs=1)
        assert line.x_descenders == pytest.approx(8, abs=1)

    def test_skewed_line(self):
        slope = 0.02
        image = ink_page([(110, 1090, 112, 140)], slope=slope)
        quad = [[100, 100], [1100, 120], [1100, 178], [100, 158]]
        page = convert([quad], ("ink",), image=image)
        (line,) = page.lines
        assert line.baseline.slope == pytest.approx(slope, abs=1e-3)
        left_baseline = line.bbox.bottom + line.baseline.intercept
        assert left_baseline == pytest.approx(140 - 10 * slope, abs=1.5)
        # The ink is 36 pixels high, and rises 20 pixels along the line
        assert line.bbox.height == pytest.approx(36 + 1000 * slope, abs=1.5)
        # The ink's own height, measured along the line, excludes the rise
        assert line.x_size == pytest.approx(36, abs=1.5)
        assert line.x_descenders == pytest.approx(8, abs=1.5)

    def test_ignores_neighbouring_lines(self):
        # The padded box reaches into the descenders of the line above and
        # the ascenders of the line below.
        image = ink_page([(110, 1090, 112, 140)])
        image[100:104, 200:1000:10] = 0
        image[154:158, 300:900:12] = 0
        page = convert([rect(100, 98, 1100, 160)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)

    def test_ignores_dense_ink_of_next_row(self):
        # In a tight table the padded box reaches the tops of the next row's
        # digits, past a gap of blank rows; they are as dense as this line.
        image = ink_page([(110, 1090, 112, 140), (110, 1090, 160, 188)])
        page = convert([rect(100, 100, 1100, 164)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)

    @pytest.mark.parametrize('rule_top', [100, 152])
    def test_ignores_table_rule(self, rule_top):
        # A ruled line between table rows crosses the padded box
        image = ink_page([(110, 1090, 112, 140)])
        image[rule_top : rule_top + 2, 100:1100] = 0
        page = convert([rect(100, 98, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)

    def test_ignores_partial_table_rule(self):
        image = ink_page([(110, 1090, 112, 140)])
        image[100:102, 100:700] = 0
        page = convert([rect(100, 98, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)

    def test_cell_between_soft_edged_rules(self):
        # A scanned table cell: rules above and below, each with a grey edge
        # row too short to count as a rule, and a vertical rule against the
        # digits whose blurred edge column survives erasing as a speck of ink
        # on every row. None of that is the cell's text.
        import numpy as np

        image = ink_page([(110, 160, 112, 140)], descenders=False)
        image[101:105, 60:240] = 0
        image[100, 60:240:5] = 0
        image[100, 61:240:5] = 0
        image[100, 62:240:5] = 0
        image[149:153, 60:240] = 0
        image[148, 60:240:5] = 0
        image[148, 61:240:5] = 0
        image[148, 62:240:5] = 0
        image[153, 60:240:2] = 0
        image[90:170, 170:172] = 0
        image[np.arange(90, 170)[np.arange(80) % 10 < 7], 172] = 0
        page = convert([rect(100, 99, 176, 154)], ("43",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)

    def test_soft_rule_edges_are_not_text(self):
        # A rule above a cell, blurred into a grey row on either side: the
        # row facing the text is not an accent, and the rule does not strike
        # through anything to join it to the row facing away.
        image = ink_page([(110, 160, 108, 140)], descenders=False)
        image[102:106, 60:240] = 0
        for x in range(60, 240, 5):
            image[101, x : x + 3] = 0
            image[106, x : x + 3] = 0
        page = convert([rect(100, 99, 176, 154)], ("43",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(108, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)

    def test_rule_near_the_top_of_the_letters_strikes_through(self):
        image = ink_page([(110, 1090, 112, 140)], descenders=False)
        image[116:118, 100:1100] = 0
        page = convert([rect(100, 100, 1100, 148)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)

    def test_underline_keeps_descenders(self):
        image = ink_page([(110, 1090, 112, 140)])
        image[142:144, 100:1100] = 0
        page = convert([rect(100, 98, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)

    def test_ignores_vertical_rule(self):
        image = ink_page([(110, 1090, 112, 140)])
        image[90:170, 600:603] = 0
        page = convert([rect(100, 98, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom == pytest.approx(148, abs=1)

    @pytest.mark.parametrize('gap, top', [(2, 106), (12, 112)])
    def test_accents_just_above_the_line(self, gap, top):
        # Accents and dots, detached from the letters by a few blank rows,
        # belong to the line; marks further up belong to another.
        image = ink_page([(110, 1090, 112, 140)])
        image[108 - gap : 112 - gap, 200:1000:15] = 0
        page = convert([rect(100, 90, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(top, abs=1)

    @pytest.mark.parametrize('text, top', [('ppm', 112), ('ABC', 120)])
    def test_text_without_ascenders(self, text, top):
        # The renderer sizes text from its top to the baseline. Ink without
        # ascenders reaches only the x-height, so it is scaled up to the
        # height of capitals, unless the text says the ink is complete.
        image = ink_page([(110, 1090, 120, 140)])
        page = convert([rect(100, 100, 1100, 158)], (text,), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(top, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)

    def test_table_row_shares_one_geometry(self):
        # Cells of one printed row: capitals, an x-height cell, one whose
        # descender is as dense as its letters, and one too faint to measure.
        cells = ['Au', 'ppm', 'kg', '0.01', 'LDI', '0.5']
        boxes = [rect(100 + 300 * c, 100, 220 + 300 * c, 158) for c in range(6)]
        ink = [(110 + 300 * c, 210 + 300 * c, 112, 140) for c in (0, 2, 3, 5)]
        image = ink_page(ink)
        image[120:140, 410:510:3] = 0  # 'ppm': x-height only
        image[140:148, 710:810] = 0  # 'kg': dense descender
        # A heading twice the size on the same row keeps its own fit
        boxes.append(rect(1900, 70, 2400, 158))
        cells.append('Title')
        image[84:140, 1910:2390:2] = 0
        page = convert(boxes, tuple(cells), image=image)
        lines = {line.text: line for line in page.lines}
        for text in ('Au', 'ppm', 'kg', '0.01', 'LDI', '0.5'):
            line = lines[text]
            assert line.bbox.bottom + line.baseline.intercept == pytest.approx(
                140, abs=1
            ), text
            assert line.bbox.top == pytest.approx(112, abs=1.5), text
        assert lines['Title'].bbox.top == pytest.approx(84, abs=1)

    def test_struck_through_line(self):
        # A rule through the middle of the letters is the line's own
        image = ink_page([(110, 1090, 112, 140)])
        image[124:126, 100:1100] = 0
        page = convert([rect(100, 98, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)
        assert line.bbox.bottom + line.baseline.intercept == pytest.approx(140, abs=1)

    def test_descenders_above_set_solid_line(self):
        # With no leading, the descenders of the line above reach into the
        # top of the box, just above this line's ink, like accents would;
        # but they run on past the box's edge.
        image = ink_page([(110, 1090, 112, 140)])
        image[96:110, 200:1000:15] = 0
        page = convert([rect(100, 104, 1100, 158)], ("ink",), image=image)
        (line,) = page.lines
        assert line.bbox.top == pytest.approx(112, abs=1)

    def test_capital_read_as_lowercase_in_row(self):
        # 'V' read as 'v' has the ink of a capital, as its row shows
        cells = ['Au', 'v', 'Pd', 'Ag', 'Al']
        boxes = [rect(100 + 300 * c, 100, 220 + 300 * c, 158) for c in range(5)]
        image = ink_page([(110 + 300 * c, 210 + 300 * c, 112, 140) for c in range(5)])
        page = convert(boxes, tuple(cells), image=image)
        for line in page.lines:
            assert line.bbox.top == pytest.approx(112, abs=1), line.text

    def test_wide_cell_follows_row(self):
        # A wide cell keeps its own slightly sloped box's slope, but sits on
        # the row's baseline, which is level like the page's prose.
        boxes = [rect(100 + 300 * c, 100, 220 + 300 * c, 158) for c in range(5)]
        boxes.append([[1700, 100], [2400, 103.5], [2400, 161.5], [1700, 158]])
        boxes += [rect(100, 1000 + 60 * i, 2000, 1050 + 60 * i) for i in range(3)]
        txts = ('Au', 'Pt', 'Pd', 'Ag', 'Al', 'a wide cell', 'p', 'q', 'r')
        image = ink_page([(110 + 300 * c, 210 + 300 * c, 112, 140) for c in range(5)])
        page = convert(boxes, txts, image=image)
        (wide,) = [line for line in page.lines if line.text == 'a wide cell']
        assert wide.baseline.slope == pytest.approx(0.005, abs=1e-3)
        centre = 2050
        y = wide.baseline.slope * (centre - wide.bbox.left)
        y += wide.bbox.bottom + wide.baseline.intercept
        assert y == pytest.approx(140, abs=1)

    def test_wide_row_follows_its_ink_not_the_page_slope(self):
        # The page's one long line has a coarse quad, steeper than the
        # print. Across a table this wide, that error would carry the row's
        # last cells onto the next row; the cells' own ink shows the slope.
        slope = 0.005
        lefts = [100 + 350 * c for c in range(7)]
        ink = [
            (left + 10, left + 110, round(112 + slope * (left - 100)), 0)
            for left in lefts
        ]
        ink = [(a, b, top, top + 28) for a, b, top, _ in ink]
        image = ink_page(ink, slope=slope)
        boxes = [rect(left, 100, left + 120, 158) for left in lefts]
        boxes.append([[100, 3000], [2300, 3022], [2300, 3060], [100, 3038]])
        txts = ('Ni', 'Cu', 'Zn', 'As', 'Sr', 'Mo', 'Ag', 'a footer')
        page = convert(boxes, txts, image=image)
        for line in page.lines:
            if line.text == 'a footer':
                continue
            centre = (line.bbox.left + line.bbox.right) / 2
            y = line.baseline.slope * (centre - line.bbox.left)
            y += line.bbox.bottom + line.baseline.intercept
            assert y == pytest.approx(140 + slope * (centre - 100), abs=1.5), line.text

    @pytest.mark.parametrize('ncells', [3, 4])
    def test_short_row_ignores_one_low_baseline(self, ncells):
        # The dense descender of an end cell reads as a low baseline; in a
        # short row it must not tilt the others, which are level.
        lefts = [100 + 700 * c for c in range(ncells)]
        ink = [(left + 10, left + 110, 112, 140) for left in lefts]
        ink[-1] = (lefts[-1] + 10, lefts[-1] + 110, 112, 147)
        image = ink_page(ink, descenders=False)
        boxes = [rect(left, 100, left + 120, 158) for left in lefts]
        txts = ('Au', 'Pt', 'Pd', 'kg')[-ncells:]
        page = convert(boxes, txts, image=image)
        for line in page.lines:
            centre = (line.bbox.left + line.bbox.right) / 2
            y = line.baseline.slope * (centre - line.bbox.left)
            y += line.bbox.bottom + line.baseline.intercept
            assert y == pytest.approx(140, abs=1), line.text

    def test_blank_box_keeps_estimate(self):
        import numpy as np

        image = np.full((3300, 2550), 255, dtype=np.uint8)
        page = convert([rect(100, 100, 1100, 158)], ("ink",), image=image)
        assert page.lines[0].bbox.top == 100

    def test_table_rows_survive_pdftotext(self, tmp_path, pdftotext):
        # With padded detection boxes, each cell's text was sized so large
        # that pdftotext merged the cells of each column into a block, and
        # read the table column by column.
        boxes, txts, ink = [], [], []
        for r in range(5):
            for c in range(6):
                left, y = 100 + 300 * c, 100 + 37 * r
                boxes.append(rect(left, y, left + 120, y + 42))
                txts.append(f'r{r}c{c}')
                ink.append((left + 5, left + 115, y + 9, y + 31))
        page = convert(boxes, tuple(txts), image=ink_page(ink, descenders=False))
        text = pdftotext(TestRendering.render(page, tmp_path))
        words = text.split()
        assert words.index('r0c5') < words.index('r1c0')

    def test_tight_header_rows_stay_apart(self, tmp_path, pdftotext):
        # A table header modelled on a lab certificate: rows of element
        # names, units and detection limits 37 pixels apart, with 20 pixel
        # capitals. Each cell is sized from its own ink, and the units
        # row's padded boxes reach the tops of the digits below.
        import numpy as np

        image = np.full((3300, 2550), 255, dtype=np.uint8)
        boxes, txts = [], []
        rows = [
            (100, ['Au', 'Pt', 'Pd', 'Ag', 'Al', 'As']),
            (137, ['kg', 'ppm', 'ppm', 'ppm', '%', 'ppm']),
            (174, ['0.02', '0.01', '0.01', '0.01', '0.5', '0.01']),
        ]
        for top, cells in rows:
            baseline = top + 20
            for c, text in enumerate(cells):
                left, right = 100 + 300 * c, 180 + 300 * c
                ink_top = baseline - 15 if text == 'ppm' else top
                image[ink_top:baseline, left:right:3] = 0
                image[ink_top:baseline, left + 1 : right : 3] = 0
                if text == 'ppm':
                    image[baseline : baseline + 6, left:right:12] = 0
                if text == 'kg':  # the bowl of the g, as dense as the letters
                    image[baseline + 2 : baseline + 6, left + 40 : right] = 0
                box_top = ink_top - 12
                if text == 'ppm' and c == 3:  # three letters' tilted box
                    boxes.append(
                        [
                            [left - 8, box_top + 4],
                            [right + 8, box_top - 4],
                            [right + 8, baseline + 16],
                            [left - 8, baseline + 24],
                        ]
                    )
                else:
                    boxes.append(rect(left - 8, box_top, right + 8, baseline + 20))
                txts.append(text)
        page = convert(boxes, tuple(txts), image=image)
        pdf = TestRendering.render(page, tmp_path)

        words = TestRendering.word_boxes(pdftotext(pdf, '-bbox'))
        extents = []
        for _top, cells in rows:
            row = [w for w in words if w[4] in cells]
            assert len(row) == len(cells)
            extents.append((min(w[1] for w in row), max(w[3] for w in row)))
            heights = [w[3] - w[1] for w in row]
            assert max(heights) < 1.1 * min(heights)
        for (_, bottom), (top, _) in itertools.pairwise(extents):
            assert bottom <= top

        # Read row by row, not with the rows' words interleaved
        assert pdftotext(pdf).split() == [t for _top, cells in rows for t in cells]


class TestHocr:
    def test_round_trip(self, tmp_path):
        quad = rotated_quad(1200, 1000, 1800, 50, 2.0)
        boxes = [*HORIZONTAL_BOXES, quad, rect(1488, 304, 1556, 970)]
        txts = (*HORIZONTAL_TXTS, "skewed <line> & more", "这是")
        page = convert(boxes, txts, None)
        hocr = tmp_path / 'page.hocr'
        hocr.write_text(ocr_tree_to_hocr(page), encoding='utf-8')
        parsed = HocrParser(hocr).parse()
        assert parsed.bbox.right == 2550
        lines = parsed.lines
        assert [ln.get_text_recursive() for ln in lines] == [
            ln.get_text_recursive() for ln in page.lines
        ]
        by_text = {ln.get_text_recursive(): ln for ln in lines}
        original = {ln.get_text_recursive(): ln for ln in page.lines}
        skewed = by_text["skewed <line> & more"]
        assert skewed.baseline.slope == pytest.approx(0.0349, abs=1e-3)

        def baseline_y(line, x):
            dx = x - line.bbox.left
            return line.bbox.bottom + line.baseline.intercept + dx * line.baseline.slope

        for text in (*HORIZONTAL_TXTS, "skewed <line> & more"):
            line = original[text]
            for x in (line.bbox.left, line.bbox.right):
                y = baseline_y(line, x)
                assert baseline_y(by_text[text], x) == pytest.approx(y, abs=1e-3)
        assert by_text["这是"].textangle == 270
        assert skewed.x_size == pytest.approx(
            original["skewed <line> & more"].x_size, abs=0.1
        )
        assert skewed.x_descenders == pytest.approx(
            original["skewed <line> & more"].x_descenders, abs=0.1
        )
        assert by_text["这是"].x_size is None
        assert lines[0].words[0].confidence == pytest.approx(0.9)

    def test_empty_page(self, tmp_path):
        hocr = tmp_path / 'page.hocr'
        hocr.write_text(ocr_tree_to_hocr(convert(None, ())), encoding='utf-8')
        assert HocrParser(hocr).parse().children == []


class TestSkew:
    @pytest.mark.parametrize('angle', [-4.0, -1.5, 0.0, 0.7, 3.0])
    def test_long_lines(self, angle):
        quads = [rotated_quad(1200, 300 + 60 * i, 1800, 45, angle) for i in range(10)]
        assert estimate_skew_angle(quads) == pytest.approx(angle, abs=0.05)

    def test_sign_matches_pil_rotate(self):
        # A line running downhill to the right has been turned clockwise.
        # PIL's Image.rotate() turns counterclockwise for positive angles,
        # so the correction is positive.
        quad = rotated_quad(1200, 300, 1800, 45, 2.0)
        (tl, tr, _, _) = quad
        assert degrees(atan2(tr[1] - tl[1], tr[0] - tl[0])) > 0
        assert estimate_skew_angle([quad]) > 0

    def test_ignores_short_and_vertical_boxes(self):
        lines = [rotated_quad(1200, 300 + 60 * i, 1800, 45, 1.0) for i in range(5)]
        noise = [rotated_quad(500, 2000 + 60 * i, 80, 45, 30.0) for i in range(20)]
        vertical = [rect(100 + 70 * i, 500, 150 + 70 * i, 1800) for i in range(20)]
        assert estimate_skew_angle(lines + noise + vertical) == pytest.approx(
            1.0, abs=0.05
        )

    def test_weighted_by_length(self):
        long_lines = [rotated_quad(1200, 300 + 60 * i, 1800, 45, 1.0) for i in range(3)]
        shortish = [rotated_quad(600, 1000 + 60 * i, 400, 45, -2.0) for i in range(4)]
        assert estimate_skew_angle(long_lines + shortish) == pytest.approx(
            1.0, abs=0.05
        )

    def test_no_text(self):
        assert estimate_skew_angle(None) == 0.0
        assert estimate_skew_angle([]) == 0.0


class TestOrientation:
    @staticmethod
    def page(vertical, n=20):
        if vertical:
            return [rect(200 + 60 * i, 300, 245 + 60 * i, 2000) for i in range(n)]
        return [rect(300, 200 + 60 * i, 2000, 245 + 60 * i) for i in range(n)]

    def test_selects_longest_lines_of_dominant_axis(self):
        quads = self.page(False, 15) + [rect(300, 2000, 600, 2045)] + self.page(True, 2)
        selected = select_orientation_lines(quads, n=10)
        assert not selected.vertical
        assert len(selected.indices) == 10
        assert 15 not in selected.indices  # short line
        assert selected.axis_share > 0.75

    def test_selects_vertical(self):
        selected = select_orientation_lines(self.page(True), n=10)
        assert selected.vertical
        assert len(selected.indices) == 10

    def test_too_few_lines(self):
        assert select_orientation_lines(self.page(False, 2)) is None
        assert select_orientation_lines(None) is None
        assert select_orientation_lines([]) is None

    def test_crops(self):
        import numpy as np

        image = np.zeros((100, 200, 3), dtype=np.uint8)
        image[10:20, 20:120] = 255
        image[10:20, 20, 0] = 7  # mark the left end of the line
        crops = orientation_crops(image, rect(20, 10, 120, 20), False)
        upright, turned = crops.upright, crops.turned
        assert upright.shape[:2] == turned.shape[:2]
        assert upright.shape[1] > upright.shape[0]
        assert (turned == upright[::-1, ::-1]).all()

    def test_vertical_crops_are_turned_horizontal(self):
        import numpy as np

        image = np.zeros((300, 100, 3), dtype=np.uint8)
        image[50, 40, 0] = 7  # top of a line reading downward
        crops = orientation_crops(image, rect(40, 50, 50, 250), True)
        downward, upward = crops.upright, crops.turned
        assert downward.shape[1] > downward.shape[0]
        assert upward.shape[1] > upward.shape[0]
        # Turned a quarter turn counterclockwise, a line that reads downward
        # starts at the left
        assert downward[:, :3, 0].max() == 7
        assert upward[:, -3:, 0].max() == 7

    @pytest.mark.parametrize(
        'vertical, upright_wins, angle',
        [
            (False, True, 0),
            (False, False, 180),
            # Lines read top to bottom: the content is turned 90 degrees
            # clockwise. Tesseract OSD reports this as "Orientation in
            # degrees: 90", which is what OCRmyPDF expects.
            (True, True, 90),
            (True, False, 270),
        ],
    )
    def test_angle(self, vertical, upright_wins, angle):
        a, b = (0.9, 0.55) if upright_wins else (0.55, 0.9)
        result = orientation_from_scores(vertical, a, b)
        assert result.angle == angle
        assert result.confidence == pytest.approx(35)

    def test_confidence_scale(self):
        # Benchmark margins on correctly oriented pages were 0.27 to 0.50;
        # OCRmyPDF's default threshold of 14 needs a margin of 0.14.
        assert orientation_from_scores(False, 0.80, 0.53).confidence == pytest.approx(
            27
        )
        assert orientation_from_scores(False, 0.60, 0.55).confidence < 14
        assert orientation_from_scores(False, 1.0, 0.0).confidence == 50

    def test_mixed_axes_lowers_confidence(self):
        assert orientation_from_scores(False, 0.9, 0.5, axis_share=0.55).confidence < 14
        assert orientation_from_scores(False, 0.9, 0.5, axis_share=0.9).confidence == (
            pytest.approx(40)
        )


class TestLanguages:
    def test_default_model_for_latin_and_cjk(self):
        default = rec_model_for_languages(['eng'])
        assert default.ocr_version == 'PP-OCRv6'
        assert (
            rec_model_for_languages(['eng', 'deu', 'fra', 'chi_sim', 'jpn']) == default
        )

    @pytest.mark.parametrize(
        'lang, rec_lang',
        [
            ('kor', 'korean'),
            ('rus', 'eslav'),
            ('bul', 'cyrillic'),
            ('ara', 'arabic'),
            ('hin', 'devanagari'),
            ('tha', 'th'),
            ('ell', 'el'),
        ],
    )
    def test_other_scripts(self, lang, rec_lang):
        model = rec_model_for_languages([lang])
        assert model.lang_type == rec_lang
        # English is understood by every recognition model
        assert rec_model_for_languages([lang, 'eng']) == model

    def test_mixed_families_rejected(self):
        with pytest.raises(BadArgsError, match="RapidOCR"):
            rec_model_for_languages(['kor', 'rus'])
        with pytest.raises(BadArgsError):
            rec_model_for_languages(['deu', 'ara'])

    def test_unsupported_language(self):
        with pytest.raises(BadArgsError):
            rec_model_for_languages(['xyz'])

    @pytest.mark.parametrize('lang', ['kat', 'vie'])
    def test_languages_no_model_reads(self, lang):
        # RapidOCR's 'ka' model reads Kannada, not Georgian. None has the
        # Vietnamese letters with tone marks, and they would be left out.
        assert lang not in rapidocr_ocr.RapidOcrEngine.languages(None)
        with pytest.raises(BadArgsError, match=lang):
            rec_model_for_languages([lang])

    def test_languages_lists_tesseract_codes(self):
        langs = rapidocr_ocr.RapidOcrEngine.languages(None)
        assert {'eng', 'deu', 'chi_sim', 'jpn', 'kor', 'rus', 'ara'} <= langs

    def test_rec_model_is_hashable(self):
        assert isinstance(rec_model_for_languages(['eng']), RecModel)
        hash(rec_model_for_languages(['eng']))


class TestMissingDependency:
    def test_clean_error_when_not_installed(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def no_rapidocr(name, *args, **kwargs):
            if name == 'rapidocr' or name.startswith('rapidocr.'):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, '__import__', no_rapidocr)
        with pytest.raises(MissingDependencyError) as excinfo:
            rapidocr_engine._import_rapidocr()
        message = str(excinfo.value)
        # uv first, with the extra quoted so that shells do not glob it
        assert "uv tool install 'ocrmypdf[rapidocr]'" in message
        assert message.index('uv tool install') < message.index('pip install')

    def test_clean_error_without_onnxruntime(self, monkeypatch):
        import builtins

        real_import = builtins.__import__

        def no_onnxruntime(name, *args, **kwargs):
            if name == 'onnxruntime' or name.startswith('onnxruntime.'):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, '__import__', no_onnxruntime)
        with pytest.raises(MissingDependencyError, match="onnxruntime"):
            rapidocr_engine._import_rapidocr()


class _FailingModelLoad:
    """Stands in for rapidocr.RapidOCR when a model cannot be loaded."""

    error: BaseException = OSError('offline')

    def __init__(self, params):
        self.params = params

    def _load_det_model(self):
        return None

    def _load_rec_model(self):
        raise self.error


def _fake_module(engine_class):
    return type(
        'rapidocr',
        (),
        {
            'RapidOCR': engine_class,
            'OCRVersion': str,
            'ModelType': str,
            'LangRec': str,
        },
    )


class TestModelDownloadFailure:
    """A recognition model RapidOCR fails to fetch gives a clean error."""

    @pytest.fixture
    def failing(self, monkeypatch):
        monkeypatch.setattr(
            rapidocr_engine, '_import_rapidocr', lambda: _fake_module(_FailingModelLoad)
        )
        monkeypatch.setattr(rapidocr_engine, '_thread_engines', threading.local())
        return _FailingModelLoad

    @pytest.mark.parametrize(
        'error',
        [
            OSError('Network is unreachable'),
            PermissionError(13, 'Permission denied'),
        ],
    )
    def test_os_errors(self, failing, monkeypatch, error):
        monkeypatch.setattr(failing, 'error', error)
        with pytest.raises(MissingDependencyError, match="korean") as excinfo:
            rapidocr_engine._get_engine(
                rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['kor']))
            )
        assert 'download' in str(excinfo.value)

    @needs_rapidocr
    def test_http_error(self, failing, monkeypatch):
        from rapidocr.utils.download_file import DownloadFileException

        monkeypatch.setattr(
            failing, 'error', DownloadFileException('Failed to download x')
        )
        with pytest.raises(MissingDependencyError, match="korean"):
            rapidocr_engine._get_engine(
                rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['kor']))
            )

    @needs_rapidocr
    def test_corrupt_model(self, failing, monkeypatch, tmp_path):
        import onnxruntime

        bad = tmp_path / 'bad.onnx'
        bad.write_bytes(b'not a model')
        try:
            onnxruntime.InferenceSession(str(bad))
        except Exception as e:  # noqa: BLE001 - whatever onnxruntime raises
            monkeypatch.setattr(failing, 'error', e)
        with pytest.raises(MissingDependencyError, match="korean"):
            rapidocr_engine._get_engine(
                rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['kor']))
            )

    def test_missing_package(self, failing, monkeypatch):
        # RapidOCR looks for python-bidi only when it loads the Arabic model
        monkeypatch.setattr(
            failing, 'error', ModuleNotFoundError("needs 'python-bidi'")
        )
        with pytest.raises(MissingDependencyError, match="python-bidi") as excinfo:
            rapidocr_engine._get_engine(
                rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['ara']))
            )
        assert 'ocrmypdf[rapidocr]' in str(excinfo.value)

    def test_programming_errors_not_hidden(self, failing, monkeypatch):
        monkeypatch.setattr(failing, 'error', KeyError('bug'))
        with pytest.raises(KeyError):
            rapidocr_engine._get_engine(
                rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['kor']))
            )


class TestCheckOptions:
    @staticmethod
    def options(*args):
        from ocrmypdf.cli import get_options_and_plugins

        options, _ = get_options_and_plugins(
            args=['--ocr-engine', 'rapidocr', *args, 'in.pdf', 'out.pdf']
        )
        return options

    @needs_rapidocr
    def test_sandwich_rejected(self):
        with pytest.raises(BadArgsError, match="sandwich"):
            rapidocr_ocr.check_options(self.options('--pdf-renderer', 'sandwich'))

    @needs_rapidocr
    def test_mixed_languages_rejected(self):
        with pytest.raises(BadArgsError):
            rapidocr_ocr.check_options(self.options('-l', 'kor+ara'))

    def test_max_side_len_option(self):
        assert self.options().rapidocr.max_side_len == 2000
        assert (
            self.options('--rapidocr-max-side-len', '4000').rapidocr.max_side_len
            == 4000
        )

    def test_other_engines_not_checked(self):
        from ocrmypdf.cli import get_options_and_plugins

        options, _ = get_options_and_plugins(
            args=['--pdf-renderer', 'sandwich', '-l', 'kor+ara', 'in.pdf', 'out.pdf']
        )
        rapidocr_ocr.check_options(options)


@pytest.fixture
def pdftotext():
    if not have_poppler_pdftotext():
        pytest.skip("poppler pdftotext not available")

    def extract(pdf: Path, *args) -> str:
        return subprocess.check_output(
            ['pdftotext', '-enc', 'UTF-8', *args, str(pdf), '-'],
            text=True,
            encoding='utf-8',
        )

    return extract


@needs_rapidocr
def test_dense_table_keeps_all_its_text_boxes():
    # RapidOCR keeps only the first max_candidates text regions it finds,
    # which it finds from the bottom of the page up. A dense table of
    # results has more, and lost its header rows.
    import numpy as np
    import rapidocr
    from rapidocr.ch_ppocr_det.utils import DBPostProcess

    params = rapidocr_engine.EngineConfig(
        2000, rec_model_for_languages(['eng'])
    ).rapidocr_params(rapidocr)
    pred = np.zeros((1, 1, 1300, 1000), dtype=np.float32)
    for row in range(50):
        for col in range(30):
            pred[0, 0, 10 + 25 * row : 22 + 25 * row, 5 + 33 * col : 30 + 33 * col] = 1
    postprocess = DBPostProcess(
        box_thresh=0.5,
        max_candidates=params['Det.max_candidates'],
        unclip_ratio=1.6,
    )
    boxes, _ = postprocess(pred, (1300, 1000))
    assert len(boxes) == 1500


class TestRendering:
    """The converted tree places text where the fpdf2 renderer expects it."""

    @staticmethod
    def render(page, tmp_path):
        from ocrmypdf.font import MultiFontManager
        from ocrmypdf.fpdf_renderer import Fpdf2PdfRenderer

        out = tmp_path / 'page.pdf'
        Fpdf2PdfRenderer(
            page=page,
            dpi=300,
            multi_font_manager=MultiFontManager(),
            invisible_text=True,
        ).render(out)
        return out

    @staticmethod
    def word_boxes(xhtml):
        return [
            (float(m[1]), float(m[2]), float(m[3]), float(m[4]), m[5])
            for m in re.finditer(
                r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" '
                r'yMax="([\d.]+)">([^<]*)</word>',
                xhtml,
            )
        ]

    def test_skewed_line_follows_quad(self, tmp_path, pdftotext):
        quad = rotated_quad(1275, 1000, 1800, 50, 2.0)
        page = convert([quad], ("alpha beta gamma delta",))
        boxes = self.word_boxes(pdftotext(self.render(page, tmp_path), '-bbox'))
        assert [b[4] for b in boxes] == ['alpha', 'beta', 'gamma', 'delta']
        # Downhill to the right, in points (72/300 of a pixel)
        assert boxes[-1][3] - boxes[0][3] > 0.8 * 1350 * sin(radians(2)) * 72 / 300

    def test_rising_line_is_not_oversized(self, tmp_path, pdftotext):
        # A line rising to the right: its box spans the rise as well as the
        # text, so sizing text from the box height would double it.
        slope = -0.04
        ink = [(110, 1090, 1052, 1080)]
        quad = [[100, 1040], [1100, 1000], [1100, 1058], [100, 1098]]
        rising = convert([quad], ("rising text line",), image=ink_page(ink, slope))
        flat = convert(
            [rect(100, 1040, 1100, 1098)], ("rising text line",), image=ink_page(ink)
        )

        def first_word(page, tmp):
            tmp.mkdir()
            boxes = self.word_boxes(pdftotext(self.render(page, tmp), '-bbox'))
            return next(b for b in boxes if b[4] == 'rising')

        f = first_word(flat, tmp_path / 'flat')
        r = first_word(rising, tmp_path / 'rising')
        # A tilted word's box is taller by its width times the slope
        tilt = (r[2] - r[0]) * abs(slope)
        assert r[3] - r[1] < 1.2 * (f[3] - f[1]) + tilt

    def test_vertical_line_reads_in_order(self, tmp_path, pdftotext):
        page = convert([rect(400, 840, 450, 1600)], ("one two three",))
        text = pdftotext(self.render(page, tmp_path))
        assert text.split() == ['one', 'two', 'three']

    @pytest.mark.parametrize(
        ('text', 'pieces', 'language'),
        [
            ('Calibration model', ['Calibration', 'm', 'odel'], 'eng'),
            ('Version 3.12 版', [*'Version3.12版'], 'chi_sim'),
            ('السلام عليكم', ['مكيلع', 'مالسلا'], 'ara'),
        ],
    )
    def test_words_can_be_found(self, tmp_path, pdftotext, text, pieces, language):
        # One place for each character, with a space between pieces
        ends = list(itertools.accumulate(len(piece) + 1 for piece in pieces))
        words = tuple(
            (piece, 0.9, rect(100 + 30 * (end - len(piece)), 100, 100 + 30 * end, 150))
            for piece, end in zip(pieces, ends, strict=True)
        )
        page = convert(
            [rect(100, 100, 130 + 30 * ends[-1], 150)],
            (text,),
            (words,),
            language=language,
        )
        found = pdftotext(self.render(page, tmp_path))
        # Leave out the marks that pdftotext puts around right-to-left text
        found = re.sub('[\u202a-\u202e]', '', found)
        assert found.split() == text.split()


@needs_rapidocr
class TestEngine:
    """Run the RapidOCR models."""

    @pytest.fixture
    def no_tesseract(self, monkeypatch):
        from ocrmypdf._exec import tesseract

        def missing(*args, **kwargs):
            raise FileNotFoundError('tesseract')

        for name in (
            'version',
            'get_languages',
            'has_thresholding',
            'get_orientation',
            'get_deskew',
            'generate_hocr',
            'generate_pdf',
        ):
            monkeypatch.setattr(tesseract, name, missing)

    def test_linn(self, resources, outpdf, no_tesseract, pdftotext):
        from .conftest import check_ocrmypdf

        check_ocrmypdf(
            resources / 'linn.pdf',
            outpdf,
            '--ocr-engine',
            'rapidocr',
            '--output-type',
            'pdf',
            '--force-ocr',
        )
        text = pdftotext(outpdf)
        assert 'LinnSequencer' in text

    def test_rotate_pages(self, resources, outdir, no_tesseract):
        from .conftest import check_ocrmypdf
        from .test_rotation import compare_images_monochrome

        out = check_ocrmypdf(
            resources / 'cardinal.pdf',
            outdir / 'out.pdf',
            '--ocr-engine',
            'rapidocr',
            '--rotate-pages',
            '--output-type',
            'pdf',
        )
        for n in range(1, 5):
            cmp = compare_images_monochrome(
                outdir,
                reference_pdf=resources / 'cardinal.pdf',
                reference_pageno=1,
                test_pdf=out,
                test_pageno=n,
            )
            assert cmp > 0.95, f"page {n} not upright"

    def test_deskew(self, resources, outdir, no_tesseract, pdftotext):
        from .conftest import check_ocrmypdf

        out = check_ocrmypdf(
            resources / 'skew.pdf',
            outdir / 'out.pdf',
            '--ocr-engine',
            'rapidocr',
            '--deskew',
            '--output-type',
            'pdf',
        )
        deskewed_angle = rapidocr_ocr.RapidOcrEngine.get_deskew(
            _rasterize(out, outdir / 'deskewed.png'), _options()
        )
        original_angle = rapidocr_ocr.RapidOcrEngine.get_deskew(
            _rasterize(resources / 'skew.pdf', outdir / 'skewed.png'), _options()
        )
        assert abs(original_angle) > 1.5  # Tesseract measures 1.9 degrees
        assert abs(deskewed_angle) < 0.5
        assert pdftotext(out).strip()


def _options(*args):
    from ocrmypdf.cli import get_options_and_plugins

    options, _ = get_options_and_plugins(
        args=['--ocr-engine', 'rapidocr', *args, 'in.pdf', 'out.pdf']
    )
    return options


def _rasterize(pdf: Path, png: Path) -> Path:
    from ocrmypdf._exec import ghostscript
    from ocrmypdf.helpers import Resolution
    from ocrmypdf.pluginspec import GhostscriptRasterDevice

    ghostscript.rasterize_pdf(
        pdf,
        png,
        raster_device=GhostscriptRasterDevice.PNGGRAY,
        raster_dpi=Resolution(150, 150),
        pageno=1,
        rotation=0,
    )
    return png


class _RecordingOcr:
    """Stands in for a RapidOCR instance, recording how it is called."""

    def __init__(self):
        self.calls = []

    def __call__(self, image, **kwargs):
        self.calls.append(kwargs)
        return type('Empty', (), {'boxes': None})()


_ENGINE_CONFIG = rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['rus']))


class _FakeRapidOCR:
    """Stands in for rapidocr.RapidOCR."""

    created: list[dict] = []
    barrier: threading.Barrier | None = None

    def __init__(self, params):
        self.created.append(params)

    def _load_det_model(self):
        return None

    def _load_rec_model(self):
        return None

    def __call__(self, image, **kwargs):
        if self.barrier is not None:
            # Two engines working at once both reach the barrier; engines
            # that take turns time out.
            self.barrier.wait(timeout=5)
        return type('Empty', (), {'boxes': None})()


@pytest.fixture
def fake_rapidocr(monkeypatch):
    """Replace the rapidocr module, and forget engines made so far."""
    _FakeRapidOCR.created = []
    _FakeRapidOCR.barrier = None
    fake_module = type(
        'rapidocr',
        (),
        {
            'RapidOCR': _FakeRapidOCR,
            'OCRVersion': str,
            'ModelType': str,
            'LangRec': str,
        },
    )
    monkeypatch.setattr(rapidocr_engine, '_import_rapidocr', lambda: fake_module)
    monkeypatch.setattr(rapidocr_engine, '_thread_engines', threading.local())
    return _FakeRapidOCR


class TestEnginePerThread:
    """OCRmyPDF's worker threads must each have their own engine.

    One engine shared by all threads makes them take turns.
    """

    def test_reused_within_a_thread(self, fake_rapidocr):
        first = rapidocr_engine._get_engine(_ENGINE_CONFIG)
        assert rapidocr_engine._get_engine(_ENGINE_CONFIG) is first
        assert len(fake_rapidocr.created) == 1

    def test_distinct_between_threads(self, fake_rapidocr):
        from concurrent.futures import ThreadPoolExecutor

        barrier = threading.Barrier(2)

        def engine_id():
            engine = rapidocr_engine._get_engine(_ENGINE_CONFIG)
            barrier.wait(timeout=5)  # keep both threads alive together
            return id(engine)

        with ThreadPoolExecutor(2) as pool:
            ids = list(pool.map(lambda _: engine_id(), range(2)))
        assert ids[0] != ids[1]
        assert len(fake_rapidocr.created) == 2

    def test_threads_run_at_once(self, fake_rapidocr, tmp_path):
        from concurrent.futures import ThreadPoolExecutor

        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (200, 100), 255).save(image, dpi=(300, 300))
        fake_rapidocr.barrier = threading.Barrier(2)
        options = _options()
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(
                    lambda _: rapidocr_ocr.RapidOcrEngine.generate_ocr(image, options),
                    range(2),
                )
            )
        assert len(results) == 2


class TestAngleClassifierDisabled:
    """RapidOCR's text line angle classifier must not run.

    On documents it turns long Latin lines and nearly all Cyrillic lines
    upside down, and recognition then returns junk with confident scores.
    """

    def test_engine_constructed_without_classifier(self, fake_rapidocr):
        rapidocr_engine._get_engine(_ENGINE_CONFIG)
        assert fake_rapidocr.created[0]['Global.use_cls'] is False

    @pytest.mark.parametrize(
        'method', ['generate_ocr', 'get_deskew', 'get_orientation']
    )
    def test_never_called_with_classifier(self, monkeypatch, tmp_path, method):
        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (200, 100), 255).save(image, dpi=(300, 300))
        ocr = _RecordingOcr()
        _use_engine(monkeypatch, ocr)
        monkeypatch.setattr(rapidocr_ocr, '_orientation_model', lambda d: None)
        getattr(rapidocr_ocr.RapidOcrEngine, method)(image, _options())
        assert ocr.calls
        assert all(call.get('use_cls') is False for call in ocr.calls)


class _SizeRecordingOcr:
    """Stands in for a RapidOCR instance; records image sizes, finds one line.

    The line it reports spans the middle half of the image's width, in the
    pixels of the image it was given.
    """

    def __init__(self):
        self.sizes = []

    def __call__(self, image, **kwargs):
        import numpy as np

        width, height = image.size
        self.sizes.append((width, height))
        left, right = width / 4, width * 3 / 4
        top, bottom = height / 2 - 20, height / 2 + 20
        quad = [[left, top], [right, top], [right, bottom], [left, bottom]]
        rec = kwargs.get('use_rec')
        return type(
            'Result',
            (),
            {
                'boxes': np.array([quad], dtype=np.float32),
                'txts': ('word',) if rec else None,
                'scores': (0.9,) if rec else None,
                'word_results': ((('word', 0.9, quad),),) if rec else None,
            },
        )()


class _ImageRecordingOcr(_SizeRecordingOcr):
    """Stands in for a RapidOCR instance; also keeps the images it was given."""

    def __init__(self):
        super().__init__()
        self.images = []

    def __call__(self, image, **kwargs):
        self.images.append(image)
        return super().__call__(image, **kwargs)


class TestDetectionImage:
    """A plugin may show RapidOCR a prepared copy of the page.

    RapidOCR detects and recognizes text in the copy; text lines are still
    fitted to the ink of the page image itself.
    """

    @staticmethod
    def _images():
        from PIL import Image, ImageDraw

        page = Image.new('L', (800, 400), 255)
        # Letter-like strokes in the upper part of the stand-in's line box,
        # which spans y = 180 to 220
        draw = ImageDraw.Draw(page)
        for x in range(200, 600, 24):
            draw.rectangle((x, 184, x + 8, 202), fill=0)
        return page, Image.new('L', page.size, 255)

    @staticmethod
    def _line_box(tree):
        return tree.children[0].children[0].bbox

    def test_read_page_detects_in_detect_image(self, monkeypatch):
        from ocrmypdf.rapidocr import EngineConfig, PageImage, read_page

        page, prepared = self._images()
        ocr = _ImageRecordingOcr()
        monkeypatch.setattr(rapidocr_engine, '_get_engine', lambda config: ocr)
        config = EngineConfig(2000, rec_model_for_languages(['eng']))
        fitted = read_page(PageImage(page, 300.0), config)
        on_paper = read_page(PageImage(prepared, 300.0), config)
        assert self._line_box(fitted) != self._line_box(on_paper)
        ocr.images.clear()
        tree = read_page(PageImage(page, 300.0), config, detect_image=prepared)
        assert ocr.images == [prepared]
        assert self._line_box(tree) == self._line_box(fitted)

    def test_read_page_detect_image_must_match_page(self, monkeypatch):
        from PIL import Image

        from ocrmypdf.rapidocr import EngineConfig, PageImage, read_page

        page, _ = self._images()
        monkeypatch.setattr(
            rapidocr_engine, '_get_engine', lambda config: _ImageRecordingOcr()
        )
        config = EngineConfig(2000, rec_model_for_languages(['eng']))
        with pytest.raises(ValueError, match='detect_image'):
            read_page(
                PageImage(page, 300.0),
                config,
                detect_image=Image.new('L', (400, 200), 255),
            )

    def test_subclass_supplies_detection_image(self, monkeypatch, tmp_path):
        page, prepared = self._images()
        path = tmp_path / 'page.png'
        page.save(path, dpi=(300, 300))
        seen = []

        class Prepared(rapidocr_ocr.RapidOcrEngine):
            @staticmethod
            def detection_image(page_image, options):
                seen.append(page_image.image.size)
                return prepared

        ocr = _ImageRecordingOcr()
        _use_engine(monkeypatch, ocr)
        Prepared().generate_ocr(path, _options())
        assert seen == [page.size]
        assert ocr.images == [prepared]
        ocr.images.clear()
        Prepared().generate_hocr(
            path, tmp_path / 'out.hocr', tmp_path / 'out.txt', _options()
        )
        assert ocr.images == [prepared]

    def test_base_engine_detects_in_page_image(self, monkeypatch, tmp_path):
        page, _ = self._images()
        path = tmp_path / 'page.png'
        page.save(path, dpi=(300, 300))
        ocr = _ImageRecordingOcr()
        _use_engine(monkeypatch, ocr)
        rapidocr_ocr.RapidOcrEngine().generate_ocr(path, _options())
        assert [im.tobytes() for im in ocr.images] == [page.tobytes()]


class _StubRecognizer:
    """Stands in for RapidOCR's recognizer; reads each crop as the next text."""

    def __init__(self, texts, scores=None):
        self.texts = list(texts)
        self.scores = scores
        self.calls = []

    def __call__(self, crops):
        from ocrmypdf.rapidocr.stacks import _Reading

        self.calls.append(crops)
        scores = self.scores or [0.95] * len(crops)
        return [
            _Reading(text, score)
            for text, score in zip(self.texts, scores, strict=False)
        ]


class TestStackedCells:
    """A tall box over a column of short table cells is split into its rows.

    RapidOCR's detector merges a narrow column of short cells, such as "1",
    "2" and "<5", into one tall box, which it then reads as a line of
    vertical text. Such a box is split into one upright line per row, read
    again; genuinely vertical text is left alone.
    """

    #: Table geometry, as on a 300 dpi scan: digits 32 pixels tall, rows 41
    #: pixels apart, and detection boxes 43 pixels thick around them
    TOP = 500
    PITCH = 41
    INK = 32
    THICKNESS = 43
    COLUMN = (990, 1060)

    @classmethod
    def row_top(cls, row):
        return cls.TOP + cls.PITCH * row

    @classmethod
    def row_centre(cls, row):
        return cls.row_top(row) + cls.INK / 2

    @staticmethod
    def blank_page():
        import numpy as np

        return np.full((3300, 2550), 255, dtype=np.uint8)

    @staticmethod
    def draw_glyph(image, left, top, height, width=18, stroke=4):
        """Ink a digit-like ring, as of '0', into a page array."""
        image[top : top + height, left : left + width] = 0
        image[
            top + stroke : top + height - stroke, left + stroke : left + width - stroke
        ] = 255

    @classmethod
    def draw_cell(cls, image, row, glyphs=2, left=None):
        left = cls.COLUMN[0] + 14 if left is None else left
        for n in range(glyphs):
            cls.draw_glyph(image, left + 22 * n, cls.row_top(row), cls.INK)

    @classmethod
    def neighbours(cls, rows):
        """Horizontal detection boxes of the row's other cells, either side."""
        boxes, txts = [], []
        for row in rows:
            centre = cls.row_centre(row)
            top, bottom = centre - cls.THICKNESS / 2, centre + cls.THICKNESS / 2
            boxes += [rect(300, top, 520, bottom), rect(1300, top, 1460, bottom)]
            txts += [f'A{4471 + row}', f'{0.25 + row:.2f}']
        return boxes, txts

    @classmethod
    def ink_neighbours(cls, image, rows):
        for row in rows:
            for left in (310, 1310):
                for n in range(5):
                    cls.draw_glyph(image, left + 24 * n, cls.row_top(row), cls.INK)

    @classmethod
    def stack_box(cls, first, last, top_pad=6, bottom_pad=6):
        return rect(
            cls.COLUMN[0],
            cls.row_top(first) - top_pad,
            cls.COLUMN[1],
            cls.row_top(last) + cls.INK + bottom_pad,
        )

    @classmethod
    def table(cls, rows=range(4), text='1243'):
        """A page with a stack of cells, one per row, and the box over them."""
        image = cls.blank_page()
        cls.ink_neighbours(image, rows)
        for row in rows:
            cls.draw_cell(image, row)
        boxes, txts = cls.neighbours(rows)
        boxes.append(cls.stack_box(rows[0], rows[-1]))
        txts.append(text)
        return image, boxes, txts

    @staticmethod
    def lines(boxes, txts, word_results=None):
        from ocrmypdf.rapidocr.stacks import _Lines

        return _Lines(boxes, tuple(txts), tuple(0.9 for _ in txts), word_results)

    @staticmethod
    def split(lines, image, recognize):
        from ocrmypdf.rapidocr.stacks import split_stacked_cells

        return split_stacked_cells(lines, image, recognize)

    def assert_untouched(self, image, boxes, txts, recognizer=None):
        recognizer = recognizer or _StubRecognizer(['x'] * 50)
        lines = self.lines(boxes, txts)
        assert self.split(lines, image, recognizer) is lines
        return recognizer

    def test_stack_split_into_rows(self):
        from ocrmypdf.rapidocr.geometry import _as_quad, _is_vertical

        image, boxes, txts = self.table()
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        (crops,) = recognizer.calls
        assert len(crops) == 4
        assert all(crop.ndim == 3 and crop.shape[2] == 3 for crop in crops)
        assert all(self.INK <= crop.shape[0] <= self.INK + 12 for crop in crops)
        assert result.txts[:-4] == tuple(txts[:-1])
        assert result.txts[-4:] == ('1', '2', '4', '3')
        assert result.scores[-4:] == (0.95,) * 4
        for row, raw in enumerate(result.boxes[-4:]):
            quad = _as_quad(raw)
            assert not _is_vertical(quad)
            ys = [p[1] for p in quad]
            xs = [p[0] for p in quad]
            assert (min(ys) + max(ys)) / 2 == pytest.approx(self.row_centre(row), abs=2)
            assert max(ys) - min(ys) == pytest.approx(self.THICKNESS, abs=4)
            assert self.COLUMN[0] <= min(xs) < max(xs) <= self.COLUMN[1]

    def test_word_results_stay_with_their_lines(self):
        image, boxes, txts = self.table()
        words = [((t, 0.9, box),) for t, box in zip(txts, boxes, strict=True)]
        result = self.split(
            self.lines(boxes, txts, words), image, _StubRecognizer('1243')
        )
        assert list(result.word_results[:-4]) == words[:-1]
        assert list(result.word_results[-4:]) == [None] * 4

    def test_clipped_cells_of_neighbouring_rows_dropped(self):
        # The box reaches into the cells of the rows above and below, which
        # have boxes of their own
        rows = range(-1, 5)
        image = self.blank_page()
        self.ink_neighbours(image, rows)
        for row in rows:
            self.draw_cell(image, row)
        boxes, txts = self.neighbours(rows)
        boxes.append(self.stack_box(0, 3, top_pad=20, bottom_pad=14))
        txts.append('1243')
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        (crops,) = recognizer.calls
        assert len(crops) == 4
        assert result.txts[-4:] == ('1', '2', '4', '3')

    def test_short_cell_on_its_row_kept(self):
        image, boxes, txts = self.table()
        # A dash, in place of the third row's digits
        top = self.row_top(2)
        image[top : top + self.INK, self.COLUMN[0] : self.COLUMN[1]] = 255
        image[top + 14 : top + 18, self.COLUMN[0] + 20 : self.COLUMN[0] + 40] = 0
        recognizer = _StubRecognizer(['1', '2', '-', '3'])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        assert result.txts[-4:] == ('1', '2', '-', '3')

    def test_table_rule_through_the_box_ignored(self):
        image, boxes, txts = self.table()
        image[:, self.COLUMN[0] + 5 : self.COLUMN[0] + 8] = 0
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        assert result.txts[-4:] == ('1', '2', '4', '3')

    def test_speck_between_rows_ignored(self):
        image, boxes, txts = self.table()
        gap = self.row_top(1) - 5
        image[gap : gap + 2, self.COLUMN[0] + 30 : self.COLUMN[0] + 32] = 0
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        assert result.txts[-4:] == ('1', '2', '4', '3')

    def test_rows_of_thick_boxes(self):
        # Descenders and marks pad some rows' boxes to twice the height of
        # their digits; the cells are as tall as the rows' text all the same
        image, boxes, txts = self.table()
        for n, box in enumerate(boxes[:-1]):
            (left, top), (right, _), _, _ = box
            boxes[n] = rect(left, top - 6, right, top + 64)
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        assert result.txts[-4:] == ('1', '2', '4', '3')

    def test_cells_taller_than_the_rows_text_left_alone(self):
        # Pairs of rotated letters run together, beside smaller text
        rows = range(4)
        image = self.blank_page()
        for row in rows:
            for left in (310, 1310):
                for n in range(5):
                    self.draw_glyph(image, left + 24 * n, self.row_top(row) + 8, 16)
            self.draw_cell(image, row)
        boxes, txts = self.neighbours(rows)
        boxes.append(self.stack_box(0, 3))
        txts.append('OCT-24')
        recognizer = self.assert_untouched(image, boxes, txts)
        assert recognizer.calls == []

    def test_letter_gaps_left_alone(self):
        # Letters set close, one per row of a dense table: the gaps between
        # them are too narrow to be gaps between rows
        image = self.blank_page()
        boxes, txts = [], []
        for n in range(8):
            top = self.TOP + 24 * n
            self.draw_glyph(image, self.COLUMN[0] + 25, top, 21)
            centre = top + 10.5
            boxes.append(rect(300, centre - 16, 520, centre + 16))
            txts.append(f'A{n}')
        boxes.append(
            rect(self.COLUMN[0], self.TOP - 6, self.COLUMN[1], self.TOP + 24 * 8)
        )
        txts.append('OCT-24-2000')
        recognizer = self.assert_untouched(image, boxes, txts)
        assert recognizer.calls == []

    def test_vertical_columns_without_rows_left_alone(self):
        # A page of vertical text: tall boxes side by side, no rows beside them
        image = self.blank_page()
        boxes, txts = [], []
        for col in range(6):
            left = 600 + 90 * col
            for n in range(8):
                top = self.TOP + 50 * n
                image[top : top + 38, left + 10 : left + 50] = 0
                image[top + 8 : top + 30, left + 18 : left + 42] = 255
            boxes.append(rect(left, self.TOP - 6, left + 60, self.TOP + 50 * 8))
            txts.append('这是一个很长的句子')
        recognizer = self.assert_untouched(image, boxes, txts)
        assert recognizer.calls == []

    def test_rotated_line_beside_table_left_alone(self):
        # Rotated text beside a table, whose letters do not sit on its rows
        rows = range(8)
        image = self.blank_page()
        self.ink_neighbours(image, rows)
        boxes, txts = self.neighbours(rows)
        for n in range(5):
            self.draw_glyph(image, self.COLUMN[0] + 25, self.TOP + 55 * n, 30)
        boxes.append(
            rect(self.COLUMN[0], self.TOP - 6, self.COLUMN[1], self.TOP + 55 * 5)
        )
        txts.append('FAX NO')
        recognizer = self.assert_untouched(image, boxes, txts)
        assert recognizer.calls == []

    def test_small_letters_on_rows_left_alone(self):
        # Rotated letters of a smaller font that happen to sit on the rows are
        # too short to be the rows' cells
        image, boxes, txts = self.table()
        image[:, self.COLUMN[0] : self.COLUMN[1]] = 255
        for row in range(4):
            self.draw_glyph(image, self.COLUMN[0] + 25, self.row_top(row) + 6, 20)
        recognizer = self.assert_untouched(image, boxes, txts)
        assert recognizer.calls == []

    def test_single_segment_left_alone(self):
        image, boxes, txts = self.table(rows=range(1), text='12')
        boxes[-1] = rect(
            self.COLUMN[0], self.TOP - 6, self.COLUMN[0] + 25, self.TOP + 38
        )
        self.assert_untouched(image, boxes, txts)

    @pytest.mark.parametrize(
        'texts, scores',
        [
            (['1', '', '4', '3'], None),
            (['1', '2', '4', '3'], [0.3, 0.4, 0.5, 0.3]),
        ],
    )
    def test_unconvincing_reading_left_alone(self, texts, scores):
        image, boxes, txts = self.table()
        recognizer = self.assert_untouched(
            image, boxes, txts, _StubRecognizer(texts, scores)
        )
        assert len(recognizer.calls) == 1

    def test_nothing_suspect_passes_through(self):
        image, boxes, txts = self.table()
        # No tall box on the page
        del boxes[-1], txts[-1]
        recognizer = self.assert_untouched(image, boxes, txts)
        assert recognizer.calls == []

    def test_no_boxes(self):
        from ocrmypdf.rapidocr.stacks import _Lines

        lines = _Lines(None, (), (), None)
        recognizer = _StubRecognizer([])
        assert self.split(lines, self.blank_page(), recognizer) is lines
        assert recognizer.calls == []

    class _TableOcr:
        """Stands in for a RapidOCR instance that reports a fixed table."""

        def __init__(self, boxes, txts):
            self.boxes, self.txts = boxes, txts

        def __call__(self, image, **kwargs):
            import numpy as np

            return type(
                'Result',
                (),
                {
                    'boxes': np.array(self.boxes, dtype=np.float32),
                    'txts': tuple(self.txts),
                    'scores': tuple(0.9 for _ in self.txts),
                    'word_results': None,
                },
            )()

    def test_read_page_joins_cells_to_their_rows(self, monkeypatch):
        from PIL import Image

        from ocrmypdf.rapidocr import EngineConfig, PageImage, read_page

        image, boxes, txts = self.table()
        ocr = self._TableOcr(boxes, txts)
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        monkeypatch.setattr(rapidocr_engine, '_get_engine', lambda config: ocr)
        monkeypatch.setattr(
            rapidocr_engine,
            '_recognize',
            lambda engine, crops: recognizer(crops),
        )
        # Large enough that the page is not shrunk, so the boxes fit it
        config = EngineConfig(4000, rec_model_for_languages(['eng']))
        tree = read_page(PageImage(Image.fromarray(image), 300.0), config)
        assert all(line.textangle is None for line in tree.lines)
        rows = [[line.text for line in para.children] for para in tree.children]
        assert rows == [
            [f'A{4471 + row}', cell, f'{0.25 + row:.2f}']
            for row, cell in enumerate('1243')
        ]

    def test_read_page_reads_detect_image(self, monkeypatch):
        from PIL import Image

        from ocrmypdf.rapidocr import EngineConfig, PageImage, read_page

        image, boxes, txts = self.table()
        ocr = self._TableOcr(boxes, txts)
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        monkeypatch.setattr(rapidocr_engine, '_get_engine', lambda config: ocr)
        monkeypatch.setattr(
            rapidocr_engine,
            '_recognize',
            lambda engine, crops: recognizer(crops),
        )
        config = EngineConfig(4000, rec_model_for_languages(['eng']))
        blank = Image.fromarray(self.blank_page())
        # The page's ink is where the detector saw it, not in the page image
        read_page(PageImage(blank, 300.0), config, detect_image=Image.fromarray(image))
        assert len(recognizer.calls) == 1
        recognizer.calls.clear()
        read_page(PageImage(Image.fromarray(image), 300.0), config, detect_image=blank)
        assert recognizer.calls == []


class TestUnreadStacks:
    """A tall box over a column of short cells that RapidOCR could not read.

    RapidOCR reads such a box as vertical text, and often reads nothing, or
    reads it so poorly that it drops the box; or it reads one character.
    Such a box is split too, but only the rows that read credibly upright
    are kept, since no credible reading of the box competes with them.
    """

    T = TestStackedCells

    @staticmethod
    def lines(boxes, txts, discarded=()):
        from ocrmypdf.rapidocr.stacks import _Lines

        return _Lines(
            boxes, tuple(txts), tuple(0.9 for _ in txts), None, discarded=discarded
        )

    @staticmethod
    def split(lines, image, recognize, **kwargs):
        from ocrmypdf.rapidocr.stacks import split_stacked_cells

        return split_stacked_cells(lines, image, recognize, **kwargs)

    def discarded_table(self, rows=range(4)):
        """A table whose stack box RapidOCR discarded."""
        image, boxes, txts = self.T.table(rows)
        stack = boxes.pop()
        txts.pop()
        return image, boxes, txts, stack

    def assert_on_rows(self, quads, rows):
        from ocrmypdf.rapidocr.geometry import _as_quad, _is_vertical

        assert len(quads) == len(rows)
        for row, raw in zip(rows, quads, strict=True):
            quad = _as_quad(raw)
            assert not _is_vertical(quad)
            ys = [p[1] for p in quad]
            centre = (min(ys) + max(ys)) / 2
            assert centre == pytest.approx(self.T.row_centre(row), abs=2)

    def test_discarded_box_split(self):
        image, boxes, txts, stack = self.discarded_table()
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts, [stack]), image, recognizer)
        (crops,) = recognizer.calls
        assert len(crops) == 4
        assert result.txts == (*txts, '1', '2', '4', '3')
        assert result.scores[-4:] == (0.95,) * 4
        assert list(result.boxes[:-4]) == boxes
        self.assert_on_rows(result.boxes[-4:], range(4))

    def test_rows_read_under_text_score_dropped(self):
        image, boxes, txts, stack = self.discarded_table()
        recognizer = _StubRecognizer(['1', '', '4', '3'], [0.9, 0.9, 0.3, 0.8])
        result = self.split(self.lines(boxes, txts, [stack]), image, recognizer)
        assert result.txts == (*txts, '1', '3')
        assert result.scores[-2:] == (0.9, 0.8)
        self.assert_on_rows(result.boxes[-2:], [0, 3])

    def test_text_score_as_given(self):
        image, boxes, txts, stack = self.discarded_table()
        recognizer = _StubRecognizer(['1', '', '4', '3'], [0.9, 0.9, 0.3, 0.8])
        lines = self.lines(boxes, txts, [stack])
        result = self.split(lines, image, recognizer, text_score=0.25)
        assert result.txts[-3:] == ('1', '4', '3')

    @pytest.mark.parametrize(
        'rows, texts',
        [
            (range(4), ['1', '', '', '']),
            # Two credible rows, but fewer than half of five
            (range(5), ['1', '', '', '', '3']),
        ],
    )
    def test_too_few_credible_rows_add_nothing(self, rows, texts):
        image, boxes, txts, stack = self.discarded_table(rows)
        recognizer = _StubRecognizer(texts)
        lines = self.lines(boxes, txts, [stack])
        assert self.split(lines, image, recognizer) is lines
        assert len(recognizer.calls) == 1

    def test_discarded_box_off_rows_not_read(self):
        image, boxes, txts, stack = self.discarded_table()
        # The row lines are far below the stack's cells
        boxes = [[[x, y + 1000] for x, y in box] for box in boxes]
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        lines = self.lines(boxes, txts, [stack])
        assert self.split(lines, image, recognizer) is lines
        assert recognizer.calls == []

    def test_discarded_smear_not_read(self):
        # A dark streak down the column, as a scanner leaves, beside the rows
        image, boxes, txts, stack = self.discarded_table()
        left, right = self.T.COLUMN
        top, bottom = self.T.row_top(0), self.T.row_top(3) + self.T.INK
        image[top:bottom, left:right] = 255
        image[top:bottom, left + 20 : left + 30] = 0
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        lines = self.lines(boxes, txts, [stack])
        assert self.split(lines, image, recognizer) is lines
        assert recognizer.calls == []

    def test_horizontal_discarded_box_ignored(self):
        image, boxes, txts, _ = self.discarded_table()
        recognizer = _StubRecognizer(['1'])
        lines = self.lines(boxes, txts, [rect(1000, 400, 1200, 440)])
        assert self.split(lines, image, recognizer) is lines
        assert recognizer.calls == []

    def test_one_character_box_split(self):
        image, boxes, txts = self.T.table(text='1')
        recognizer = _StubRecognizer(['1', '2', '4', '3'], [0.9, 0.9, 0.3, 0.8])
        result = self.split(self.lines(boxes, txts), image, recognizer)
        assert result.txts == (*txts[:-1], '1', '2', '3')
        self.assert_on_rows(result.boxes[-3:], [0, 1, 3])

    def test_one_character_box_off_rows_stays(self):
        image, boxes, txts = self.T.table(text='1')
        boxes[:-1] = [[[x, y + 1000] for x, y in box] for box in boxes[:-1]]
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        lines = self.lines(boxes, txts)
        assert self.split(lines, image, recognizer) is lines
        assert recognizer.calls == []

    def test_one_character_box_read_poorly_stays(self):
        image, boxes, txts = self.T.table(text='1')
        recognizer = _StubRecognizer(['1', '', '', ''])
        lines = self.lines(boxes, txts)
        assert self.split(lines, image, recognizer) is lines

    def test_cells_of_overlapping_boxes_not_doubled(self):
        # The detector's tall boxes overlap by a row: one read as vertical
        # text, one discarded
        rows = range(7)
        image, boxes, txts = self.T.table(rows)
        boxes[-1] = self.T.stack_box(0, 3)
        recognizer = _StubRecognizer('12437890')
        discarded = [self.T.stack_box(3, 6)]
        result = self.split(self.lines(boxes, txts, discarded), image, recognizer)
        assert len(recognizer.calls[0]) == 8
        assert result.txts[-7:] == tuple('1243890')
        self.assert_on_rows(result.boxes[-7:], rows)

    def test_cells_already_read_not_doubled(self):
        # RapidOCR also kept a box of its own for the second row's cell
        image, boxes, txts, stack = self.discarded_table()
        centre = self.T.row_centre(1)
        left, right = self.T.COLUMN
        half = self.T.THICKNESS / 2
        boxes.append(rect(left + 4, centre - half, right - 4, centre + half))
        txts.append('2')
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        result = self.split(self.lines(boxes, txts, [stack]), image, recognizer)
        assert result.txts == (*txts, '1', '4', '3')
        self.assert_on_rows(result.boxes[-3:], [0, 2, 3])

    def test_one_recognizer_call_per_page(self):
        # A stack read as vertical text, and beside it one RapidOCR discarded
        image, boxes, txts = self.T.table()
        column = (1100, 1170)
        for row in range(4):
            self.T.draw_cell(image, row, left=column[0] + 14)
        discarded = rect(
            column[0],
            self.T.row_top(0) - 6,
            column[1],
            self.T.row_top(3) + self.T.INK + 6,
        )
        recognizer = _StubRecognizer('12435678')
        result = self.split(self.lines(boxes, txts, [discarded]), image, recognizer)
        (crops,) = recognizer.calls
        assert len(crops) == 8
        assert result.txts[-8:] == tuple('12435678')


class _StepsOcr:
    """Stands in for a RapidOCR instance, running its steps as RapidOCR does.

    It finds fixed lines, given in the pixels of a page, in the image it is
    given, which may be that page shrunk. Like RapidOCR, it detects in a
    smaller copy, maps its boxes back to the image it was given in place,
    and then drops lines that read nothing or score under its text score.
    """

    text_score = 0.5

    def __init__(self, page_size, boxes, txts, scores):
        self.page_size = page_size
        self.boxes, self.txts, self.scores = boxes, txts, scores
        self.use_rec = True

    def __call__(self, img, **kwargs):
        self.update_params(**kwargs)
        ori_img = self.load_img(img)
        img, op_record = self.preprocess_img(ori_img)
        det_res, cls_res, rec_res, crops = self.run_ocr_steps(img, op_record)
        return self.build_final_output(
            ori_img, det_res, cls_res, rec_res, crops, op_record
        )

    def update_params(self, use_rec=None, **kwargs):
        if use_rec is not None:
            self.use_rec = use_rec

    def load_img(self, img):
        import numpy as np

        return np.asarray(img)

    def preprocess_img(self, ori_img):
        small = ori_img[::2, ::2]
        return small, {
            'preprocess': {
                'ratio_h': ori_img.shape[0] / small.shape[0],
                'ratio_w': ori_img.shape[1] / small.shape[1],
            }
        }

    def run_ocr_steps(self, img, op_record):
        import numpy as np

        # From the page's pixels to those of the smaller copy
        page_w, page_h = self.page_size
        img_h, img_w = img.shape[:2]
        boxes = np.array(self.boxes, dtype=np.float32) * (
            img_w / page_w,
            img_h / page_h,
        )
        det_res = type('Det', (), {'boxes': boxes, 'scores': [0.9] * len(boxes)})()
        rec_res = type(
            'Rec',
            (),
            {
                'txts': tuple(self.txts) if self.use_rec else None,
                'scores': tuple(self.scores) if self.use_rec else None,
            },
        )()
        return det_res, None, rec_res, []

    def build_final_output(self, ori_img, det_res, cls_res, rec_res, crops, op_record):
        import numpy as np

        # In place, as RapidOCR maps them
        det_res.boxes[:, :, 0] *= op_record['preprocess']['ratio_w']
        det_res.boxes[:, :, 1] *= op_record['preprocess']['ratio_h']
        if rec_res.txts is None:
            return type('Result', (), {'boxes': det_res.boxes})()
        kept = [
            n
            for n, (text, score) in enumerate(
                zip(rec_res.txts, rec_res.scores, strict=True)
            )
            if text.strip() and score >= self.text_score
        ]
        return type(
            'Result',
            (),
            {
                'boxes': np.array([det_res.boxes[n] for n in kept]),
                'txts': tuple(rec_res.txts[n] for n in kept),
                'scores': tuple(rec_res.scores[n] for n in kept),
                'word_results': None,
            },
        )()


class TestDiscardedBoxes:
    """Boxes that RapidOCR detected but discarded reach the stack splitter."""

    T = TestStackedCells

    def page(self, stack_text, stack_score):
        from PIL import Image

        image, boxes, txts = self.T.table(text=stack_text)
        scores = [0.9] * (len(txts) - 1) + [stack_score]
        return Image.fromarray(image), boxes, txts, scores

    @needs_rapidocr
    @pytest.mark.parametrize('max_side_len', [4000, 2000])
    @pytest.mark.parametrize('text, score', [('', 0.0), ('AA', 0.4)])
    def test_in_page_image_pixels(self, max_side_len, text, score):
        image, boxes, txts, scores = self.page(text, score)
        ocr = _StepsOcr(image.size, boxes, txts, scores)
        result = rapidocr_engine._ocr(ocr, image, max_side_len, rec=True)
        assert result.txts == tuple(txts[:-1])
        (discarded,) = result.discarded
        assert discarded.ravel().tolist() == pytest.approx(
            [v for point in boxes[-1] for v in point], abs=3
        )
        assert result.text_score == 0.5

    @needs_rapidocr
    def test_kept_boxes_not_discarded(self):
        image, boxes, txts, scores = self.page('1243', 0.9)
        ocr = _StepsOcr(image.size, boxes, txts, scores)
        result = rapidocr_engine._ocr(ocr, image, 4000, rec=True)
        assert result.txts == tuple(txts)
        assert len(result.discarded) == 0

    def test_not_kept_without_recognition(self):
        image, boxes, txts, scores = self.page('', 0.0)
        ocr = _StepsOcr(image.size, boxes, txts, scores)
        result = rapidocr_engine._ocr(ocr, image, 4000, rec=False)
        assert len(result.boxes) == len(boxes)
        assert len(result.discarded) == 0

    def test_engine_without_steps(self):
        image, boxes, txts, _ = self.page('', 0.0)
        ocr = TestStackedCells._TableOcr(boxes[:-1], txts[:-1])
        result = rapidocr_engine._ocr(ocr, image, 4000, rec=True)
        assert result.txts == tuple(txts[:-1])
        assert len(result.discarded) == 0

    def test_misaligned_readings_give_nothing(self):
        image, boxes, txts, scores = self.page('', 0.0)

        class _Misaligned(_StepsOcr):
            """Reads one box fewer than it detects."""

            def run_ocr_steps(self, img, op_record):
                det_res, cls_res, rec_res, crops = super().run_ocr_steps(img, op_record)
                rec_res.txts = rec_res.txts[:-1]
                rec_res.scores = rec_res.scores[:-1]
                return det_res, cls_res, rec_res, crops

            def build_final_output(self, ori_img, det_res, *args):
                det_res.boxes = det_res.boxes[:-1]
                return super().build_final_output(ori_img, det_res, *args)

        ocr = _Misaligned(image.size, boxes, txts, scores)
        result = rapidocr_engine._ocr(ocr, image, 4000, rec=True)
        assert result.txts == tuple(txts[:-1])
        assert len(result.discarded) == 0
        assert 'build_final_output' not in vars(ocr)

    @needs_rapidocr
    @pytest.mark.parametrize('max_side_len', [4000, 2000])
    def test_read_page_splits_discarded_stack(self, monkeypatch, max_side_len):
        from ocrmypdf.rapidocr import EngineConfig, PageImage, read_page

        image, boxes, txts, scores = self.page('', 0.0)
        ocr = _StepsOcr(image.size, boxes, txts, scores)
        recognizer = _StubRecognizer(['1', '2', '4', '3'])
        monkeypatch.setattr(rapidocr_engine, '_get_engine', lambda config: ocr)
        monkeypatch.setattr(
            rapidocr_engine, '_recognize', lambda engine, crops: recognizer(crops)
        )
        config = EngineConfig(max_side_len, rec_model_for_languages(['eng']))
        tree = read_page(PageImage(image, 300.0), config)
        assert len(recognizer.calls) == 1
        assert all(line.textangle is None for line in tree.lines)
        rows = [[line.text for line in para.children] for para in tree.children]
        assert rows == [
            [f'A{4471 + row}', cell, f'{0.25 + row:.2f}']
            for row, cell in enumerate('1243')
        ]


def _table_with_narrow_column(rotated_text=None, column=None):
    """A 300 dpi table with a narrow column of one- and two-character cells.

    RapidOCR's detector merges some of the narrow column's cells into tall
    boxes.
    """
    column = NARROW_COLUMN if column is None else column
    from PIL import Image, ImageDraw, ImageFont

    font_file = Path(rapidocr_ocr.__file__).parents[1] / 'data' / 'NotoSans-Regular.ttf'
    font = ImageFont.truetype(str(font_file), 44)
    image = Image.new('L', (1700, 900), 255)
    draw = ImageDraw.Draw(image)
    for row, cell in enumerate(column):
        y = 100 + 41 * row
        draw.text((100, y), f'A{4471 + row}', font=font, fill=0)
        draw.text((400, y), f'{12.5 + row:.1f}', font=font, fill=0)
        draw.text((620, y), cell, font=font, fill=0)
        draw.text((780, y), f'{0.031 * (row + 1):.3f}', font=font, fill=0)
        draw.text((1050, y), f'{140 + 7 * row}', font=font, fill=0)
    if rotated_text:
        small = ImageFont.truetype(str(font_file), 30)
        strip = Image.new('L', (700, 60), 255)
        ImageDraw.Draw(strip).text((10, 5), rotated_text, font=small, fill=0)
        image.paste(strip.rotate(-90, expand=True), (1500, 100))
    return image.point(lambda v: 0 if v < 128 else 255)


NARROW_COLUMN = ['1', '2', '<5', '12', '<5', '<5', '<5', '3', '<1', '<1']
#: A narrow column whose tall box RapidOCR reads so poorly that it drops it
UNREAD_COLUMN = ['<1'] * 10


@needs_rapidocr
class TestStackedCellsLive:
    @staticmethod
    def read(image):
        from ocrmypdf.rapidocr import EngineConfig, PageImage, read_page

        config = EngineConfig(2000, rec_model_for_languages(['eng']))
        return read_page(PageImage(image, 300.0), config)

    def test_detector_merges_narrow_column(self):
        from ocrmypdf.rapidocr.geometry import _as_quad, _is_vertical

        image = _table_with_narrow_column()
        result = rapidocr_engine._ocr(
            rapidocr_engine._get_engine(
                rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['eng']))
            ),
            image,
            2000,
            rec=True,
        )
        assert any(
            _is_vertical(_as_quad(box)) and len(text) > 1
            for box, text in zip(result.boxes, result.txts, strict=True)
        )

    def test_narrow_column_read_upright_on_its_rows(self):
        tree = self.read(_table_with_narrow_column())
        assert all(line.textangle is None for line in tree.lines)
        cells = []
        for para in tree.children:
            assert len(para.children) == 5, [ln.text for ln in para.children]
            cells.append(para.children[2].text)
        assert cells == NARROW_COLUMN

    def test_detector_discards_unread_column(self):
        from ocrmypdf.rapidocr.geometry import _as_quad, _is_vertical

        config = rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['eng']))
        result = rapidocr_engine._ocr(
            rapidocr_engine._get_engine(config),
            _table_with_narrow_column(column=UNREAD_COLUMN),
            2000,
            rec=True,
        )
        assert not any(_is_vertical(_as_quad(box)) for box in result.boxes)
        assert any(_is_vertical(_as_quad(box)) for box in result.discarded)

    def test_unread_column_read_upright_on_its_rows(self):
        tree = self.read(_table_with_narrow_column(column=UNREAD_COLUMN))
        cells = []
        for para in tree.children:
            assert len(para.children) == 5, [ln.text for ln in para.children]
            cells.append(para.children[2].text)
        assert cells == UNREAD_COLUMN

    def test_rotated_line_beside_table_stays_vertical(self):
        tree = self.read(_table_with_narrow_column('FAX NO. 18077273183'))
        vertical = [line for line in tree.lines if line.textangle is not None]
        assert [line.textangle for line in vertical] == [270]
        assert vertical[0].text.replace(' ', '') == 'FAXNO.18077273183'


class TestDownscale:
    """Large page images are shrunk for RapidOCR with an antialiasing filter.

    RapidOCR's own downscale to its longest side limit interpolates without
    filtering, which breaks up thin strokes such as '<' on images rendered at
    a much higher resolution than the limit.
    """

    @staticmethod
    def _page(tmp_path, width, height):
        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (width, height), 255).save(image, dpi=(400, 400))
        return image

    @pytest.mark.parametrize(
        'method, longest',
        [('generate_ocr', 2000), ('get_deskew', 2000), ('get_orientation', 1280)],
    )
    def test_engine_never_sees_more_than_max_side_len(
        self, monkeypatch, tmp_path, method, longest
    ):
        ocr = _SizeRecordingOcr()
        _use_engine(monkeypatch, ocr)
        monkeypatch.setattr(rapidocr_ocr, '_orientation_model', lambda d: None)
        image = self._page(tmp_path, 4400, 3400)
        getattr(rapidocr_ocr.RapidOcrEngine, method)(image, _options())
        assert ocr.sizes
        assert all(max(size) == longest for size in ocr.sizes)

    def test_orientation_follows_smaller_max_side_len(self, monkeypatch, tmp_path):
        ocr = _SizeRecordingOcr()
        _use_engine(monkeypatch, ocr)
        monkeypatch.setattr(rapidocr_ocr, '_orientation_model', lambda d: None)
        image = self._page(tmp_path, 4400, 3400)
        options = _options('--rapidocr-max-side-len', '1000')
        rapidocr_ocr.RapidOcrEngine.get_orientation(image, options)
        assert ocr.sizes == [(1000, 773)]

    def test_follows_max_side_len_option(self, monkeypatch, tmp_path):
        ocr = _SizeRecordingOcr()
        _use_engine(monkeypatch, ocr)
        image = self._page(tmp_path, 4400, 3400)
        options = _options('--rapidocr-max-side-len', '3000')
        rapidocr_ocr.RapidOcrEngine.generate_ocr(image, options)
        assert ocr.sizes == [(3000, 2318)]

    def test_small_image_unchanged(self, monkeypatch, tmp_path):
        ocr = _SizeRecordingOcr()
        _use_engine(monkeypatch, ocr)
        image = self._page(tmp_path, 1600, 1200)
        rapidocr_ocr.RapidOcrEngine.generate_ocr(image, _options())
        assert ocr.sizes == [(1600, 1200)]

    def test_text_placed_in_page_image_pixels(self, monkeypatch, tmp_path):
        ocr = _SizeRecordingOcr()
        _use_engine(monkeypatch, ocr)
        image = self._page(tmp_path, 4400, 3400)
        page, text = rapidocr_ocr.RapidOcrEngine.generate_ocr(image, _options())
        assert text.strip() == 'word'
        assert page.bbox == BoundingBox(left=0, top=0, right=4400, bottom=3400)
        assert page.dpi == pytest.approx(400, abs=0.01)
        line = page.children[0].children[0]
        assert line.bbox.left == pytest.approx(1100, abs=3)
        assert line.bbox.right == pytest.approx(3300, abs=3)
        word = line.children[0]
        assert word.bbox.left == pytest.approx(1100, abs=3)
        assert word.bbox.right == pytest.approx(3300, abs=3)

    def test_fine_detail_averaged_not_aliased(self):
        import numpy as np
        from PIL import Image

        # One-pixel black and white columns, shrunk by a factor that is not a
        # whole number: a filter that averages gives even grey; interpolation
        # without one gives stripes.
        stripes = np.zeros((300, 4401), dtype=np.uint8)
        stripes[:, ::2] = 255
        shrunk = rapidocr_engine._shrink(Image.fromarray(stripes), 2000)
        assert shrunk.image.size == (2000, 136)
        middle = np.asarray(shrunk.image)[20:-20, 20:-20].astype(float)
        assert middle.std() < 16


RUSSIAN_LINES = [
    "Старая железнодорожная станция стоит на краю посёлка уже больше ста лет.",
    "Её построили в тысяча девятьсот восьмом году, когда через эти места",
    "прокладывали новую линию, и с тех пор здание почти не изменилось.",
    "Когда-то здесь останавливались все поезда, идущие на восток. На перроне",
    "продавали горячие пирожки, молоко и яблоки, а в зале ожидания было шумно.",
]


@pytest.fixture
def cyrillic_page(tmp_path):
    """A 200 dpi page of full-width Russian lines."""
    from PIL import Image, ImageDraw, ImageFont

    try:
        font_file = subprocess.check_output(
            ['fc-match', '-f', '%{file}', 'DejaVu Serif:lang=ru'], text=True
        )
        font = ImageFont.truetype(font_file, 34)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("no font with Cyrillic glyphs")
    image = Image.new('L', (1700, 600), 255)
    draw = ImageDraw.Draw(image)
    for n, line in enumerate(RUSSIAN_LINES):
        draw.text((60, 60 + 95 * n), line, font=font, fill=0)
    path = tmp_path / 'ru.png'
    image.save(path, dpi=(200, 200))
    return path


def _words(text):
    return re.findall(r'\w+', text.lower())


@needs_rapidocr
class TestCyrillic:
    def test_recognized(self, cyrillic_page):
        options = _options('-l', 'rus')
        _page, text = rapidocr_ocr.RapidOcrEngine.generate_ocr(cyrillic_page, options)
        expected = _words(' '.join(RUSSIAN_LINES))
        found = set(_words(text))
        missing = [w for w in expected if w not in found]
        assert len(missing) <= 0.05 * len(expected), text

    @pytest.mark.parametrize('turn', [0, 90, 180, 270])
    def test_orientation(self, cyrillic_page, tmp_path, turn):
        from PIL import Image

        turned = tmp_path / f'turned{turn}.png'
        with Image.open(cyrillic_page) as im:
            # PIL turns counterclockwise; Tesseract's "Orientation in degrees"
            # for content turned counterclockwise by 90 is 270.
            im.rotate(turn, expand=True).save(turned)
        result = rapidocr_ocr.RapidOcrEngine.get_orientation(
            turned, _options('-l', 'rus')
        )
        assert result.angle == (360 - turn) % 360
        assert result.confidence >= 14


# --------------------------------------------------------------------------
# Page orientation model


def _direction(angle, probability):
    return rapidocr_orientation.ModelOrientation(angle=angle, probability=probability)


def _votes(along, sideways):
    return rapidocr_orientation.AxisVotes(along=along, sideways=sideways)


class TestAxisVotes:
    def test_length_weighted_and_normalised(self):
        # 20 horizontal lines 1700 px long on a page 2200 px high
        quads = TestOrientation.page(False, 20)
        votes = rapidocr_orientation.axis_votes(quads, (2550, 3300))
        assert votes.along == pytest.approx(20 * 1700 / 3300)
        assert votes.sideways == 0

    def test_vertical(self):
        votes = rapidocr_orientation.axis_votes(
            TestOrientation.page(True, 5), (3300, 2550)
        )
        assert votes.along == 0
        assert votes.sideways == pytest.approx(5 * 1700 / 3300)

    def test_square_boxes_do_not_vote(self):
        votes = rapidocr_orientation.axis_votes([rect(0, 0, 100, 90)], (1000, 1000))
        assert votes == _votes(0, 0)

    def test_no_boxes(self):
        assert rapidocr_orientation.axis_votes(None, (100, 100)) == _votes(0, 0)

    @pytest.mark.parametrize(
        'along, sideways, axis',
        [
            (10, 0, 'along'),
            (0, 10, 'sideways'),
            (10, 4, 'along'),
            (4, 10, 'sideways'),
            (6, 4, 'unclear'),  # mixed
            (0.3, 0, 'unclear'),  # too little text
            (0, 0, 'unclear'),
        ],
    )
    def test_page_axis(self, along, sideways, axis):
        assert rapidocr_orientation.page_axis(_votes(along, sideways)).value == axis


class TestCombineOrientation:
    """The model never decides alone; the line boxes must agree."""

    combine = staticmethod(rapidocr_orientation.combine_orientation)

    @pytest.mark.parametrize('angle', [90, 270])
    def test_sideways_page_turned_as_the_model_says(self, angle):
        result = self.combine(_votes(0.5, 12), _direction(angle, 0.95))
        assert result.angle == angle
        assert result.confidence > 20

    @pytest.mark.parametrize('angle', [0, 180])
    def test_sideways_page_model_disagrees(self, angle):
        result = self.combine(_votes(0.5, 12), _direction(angle, 0.95))
        assert result.confidence == 0
        assert result.angle == 0

    def test_sideways_page_model_unsure(self):
        result = self.combine(_votes(0, 12), _direction(90, 0.4))
        assert result.confidence == 0

    def test_upright_page(self):
        result = self.combine(_votes(12, 0), _direction(0, 0.95))
        assert result.angle == 0

    def test_upright_page_model_unsure(self):
        result = self.combine(_votes(12, 0), _direction(180, 0.3))
        assert result == (0, 0.0)

    @pytest.mark.parametrize('angle', [90, 270])
    def test_upright_page_model_says_sideways(self, angle):
        # Charts and maps that are upright, but which the model would turn
        assert self.combine(_votes(12, 0.4), _direction(angle, 0.95)) == (0, 0.0)

    def test_upside_down_needs_recognition(self):
        assert rapidocr_orientation.needs_recognition(
            _votes(12, 0), _direction(180, 0.9)
        )
        assert not rapidocr_orientation.needs_recognition(
            _votes(12, 0), _direction(0, 0.9)
        )
        assert not rapidocr_orientation.needs_recognition(
            _votes(0, 12), _direction(90, 0.9)
        )
        assert not rapidocr_orientation.needs_recognition(
            _votes(12, 0), _direction(180, 0.4)
        )
        # Without recognition, an upside down reading is not acted on
        assert self.combine(_votes(12, 0), _direction(180, 0.9)) == (0, 0.0)

    def test_upside_down_when_recognition_agrees(self):
        recognition = orientation_from_scores(False, 0.55, 0.9)
        result = self.combine(_votes(12, 0), _direction(180, 0.9), recognition)
        assert result.angle == 180
        assert result.confidence > 20

    def test_upside_down_when_recognition_disagrees(self):
        recognition = orientation_from_scores(False, 0.9, 0.55)
        result = self.combine(_votes(12, 0), _direction(180, 0.9), recognition)
        assert result == (0, 0.0)

    def test_weak_sideways_reading_needs_recognition(self):
        # Dense tables of small figures leave the model less sure
        assert rapidocr_orientation.needs_recognition(
            _votes(0, 12), _direction(270, 0.55)
        )
        assert not rapidocr_orientation.needs_recognition(
            _votes(0, 12), _direction(270, 0.9)
        )
        assert not rapidocr_orientation.needs_recognition(
            _votes(0, 12), _direction(0, 0.55)
        )
        # A weak upright reading changes nothing, so needs no confirmation
        assert not rapidocr_orientation.needs_recognition(
            _votes(12, 0), _direction(0, 0.55)
        )

    def test_weak_sideways_reading_confirmed(self):
        weak = _direction(270, 0.55)
        assert self.combine(_votes(0, 12), weak) == (0, 0.0)  # unconfirmed
        agrees = orientation_from_scores(True, 0.55, 0.9)  # 270
        confirmed = self.combine(_votes(0, 12), weak, agrees)
        assert confirmed.angle == 270
        assert confirmed.confidence > 20
        disagrees = orientation_from_scores(True, 0.9, 0.55)  # 90
        assert self.combine(_votes(0, 12), weak, disagrees) == (0, 0.0)

    def test_unclear_axis(self):
        assert self.combine(_votes(6, 5), _direction(90, 0.99)) == (0, 0.0)
        assert self.combine(_votes(0, 0), _direction(0, 0.25)) == (0, 0.0)

    def test_confidence_on_tesseract_scale(self):
        threshold = 14  # --rotate-pages-threshold default
        strong = self.combine(_votes(0, 12), _direction(90, 0.93))
        weak_model = self.combine(_votes(0, 12), _direction(90, 0.52))
        weak_axis = self.combine(_votes(4, 9), _direction(90, 0.93))
        assert strong.confidence > threshold + 8
        assert weak_model.confidence < threshold
        assert weak_axis.confidence < strong.confidence
        assert strong.confidence <= 30


class TestOrientationPreprocessing:
    @pytest.mark.parametrize('size', [(2550, 3300), (3300, 2550), (300, 200)])
    @pytest.mark.parametrize('mode', ['L', 'RGB'])
    def test_shape_and_dtype(self, size, mode):
        import numpy as np
        from PIL import Image

        batch = rapidocr_orientation.orientation_model_input(Image.new(mode, size, 255))
        assert batch.shape == (1, 3, 224, 224)
        assert batch.dtype == np.float32
        # White, normalised with ImageNet's mean and deviation
        assert batch[0, 0].max() == pytest.approx((1 - 0.485) / 0.229, rel=1e-4)

    def test_centre_crop(self):
        from PIL import Image, ImageDraw

        # A black square in the middle survives the crop; the margins do not
        image = Image.new('L', (1000, 2000), 255)
        ImageDraw.Draw(image).rectangle((0, 0, 999, 299), fill=0)
        ImageDraw.Draw(image).rectangle((400, 900, 600, 1100), fill=0)
        batch = rapidocr_orientation.orientation_model_input(image)
        channel = batch[0, 0]
        assert channel[0].min() > 2  # top margin cropped away: white
        assert channel[112, 112] < -2  # black centre


class _FakeSession:
    def __init__(self, output):
        self.output = output
        self.fed = None

    def get_inputs(self):
        return [type('Input', (), {'name': 'x'})()]

    def run(self, output_names, feed):
        self.fed = feed
        import numpy as np

        return [np.array([self.output], dtype=np.float32)]


class TestDocOrientationModel:
    @pytest.mark.parametrize(
        'output, angle',
        [
            ([0.9, 0.05, 0.03, 0.02], 0),
            ([0.05, 0.9, 0.03, 0.02], 90),
            ([0.03, 0.05, 0.9, 0.02], 180),
            ([0.02, 0.05, 0.03, 0.9], 270),
        ],
    )
    def test_classes(self, output, angle):
        from PIL import Image

        session = _FakeSession(output)
        model = rapidocr_orientation.DocOrientationModel(session=session)
        result = model(Image.new('L', (400, 600), 255))
        assert result.angle == angle
        assert result.probability == pytest.approx(0.9)
        assert session.fed['x'].shape == (1, 3, 224, 224)


def _model_bytes():
    return b'pretend this is an ONNX model'


@pytest.fixture
def model_file(monkeypatch, tmp_path):
    """Point the orientation model's download at fake content."""
    import hashlib

    content = _model_bytes()
    monkeypatch.setattr(
        rapidocr_models,
        'ORIENTATION_MODEL',
        rapidocr_models.ModelFile(
            filename='doc_ori.onnx',
            url='https://example.invalid/inference.onnx',
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        ),
    )
    first, second = tmp_path / 'rapidocr', tmp_path / 'cache'
    monkeypatch.setattr(
        rapidocr_models,
        'orientation_model_dirs',
        lambda model_dir=None: [first, second],
    )
    return first, second


class _Response:
    def __init__(self, content):
        import io

        self.stream = io.BytesIO(content)

    def read(self, n=-1):
        return self.stream.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestOrientationModelDownload:
    def test_download_verified_and_stored(self, model_file, monkeypatch):
        calls = []

        def urlopen(url, timeout):
            calls.append((url, timeout))
            return _Response(_model_bytes())

        monkeypatch.setattr(rapidocr_models, '_urlopen', urlopen)
        path = rapidocr_models.download_orientation_model()
        assert path == model_file[0] / 'doc_ori.onnx'
        assert path.read_bytes() == _model_bytes()
        assert calls[0][1] > 0  # a timeout is set
        # Found without downloading again
        assert rapidocr_models.download_orientation_model() == path
        assert len(calls) == 1
        assert list(model_file[0].iterdir()) == [path]  # no temporary files

    @pytest.mark.skipif(sys.platform == 'win32', reason="POSIX permissions")
    def test_readable_by_other_users(self, model_file, monkeypatch):
        # For example, a model fetched by root while building a container
        # image, and used by an unprivileged user
        monkeypatch.setattr(
            rapidocr_models, '_urlopen', lambda url, timeout: _Response(_model_bytes())
        )
        path = rapidocr_models.download_orientation_model()
        assert path.stat().st_mode & 0o044 == 0o044

    def test_unwritable_directory_uses_cache(self, model_file, monkeypatch):
        first, second = model_file
        first.write_text('a file where a directory should be')
        monkeypatch.setattr(
            rapidocr_models, '_urlopen', lambda url, timeout: _Response(_model_bytes())
        )
        assert rapidocr_models.download_orientation_model() == second / 'doc_ori.onnx'

    def test_checksum_mismatch(self, model_file, monkeypatch):
        monkeypatch.setattr(
            rapidocr_models,
            '_urlopen',
            lambda url, timeout: _Response(b'X' * len(_model_bytes())),
        )
        with pytest.raises(MissingDependencyError, match="checksum"):
            rapidocr_models.download_orientation_model()
        assert not any(model_file[0].iterdir())

    @pytest.mark.parametrize(
        'error',
        [
            OSError('Network is unreachable'),
            TimeoutError('timed out'),
        ],
    )
    def test_network_errors(self, model_file, monkeypatch, error):
        import urllib.error

        def urlopen(url, timeout):
            raise error

        monkeypatch.setattr(rapidocr_models, '_urlopen', urlopen)
        with pytest.raises(MissingDependencyError, match="orientation model"):
            rapidocr_models.download_orientation_model()

        def http_error(url, timeout):
            raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)  # type: ignore[arg-type]

        monkeypatch.setattr(rapidocr_models, '_urlopen', http_error)
        with pytest.raises(MissingDependencyError, match="404"):
            rapidocr_models.download_orientation_model()

    def test_damaged_file_replaced(self, model_file, monkeypatch):
        first, _ = model_file
        first.mkdir()
        (first / 'doc_ori.onnx').write_bytes(b'truncated')
        monkeypatch.setattr(
            rapidocr_models, '_urlopen', lambda url, timeout: _Response(_model_bytes())
        )
        path = rapidocr_models.download_orientation_model()
        assert path.read_bytes() == _model_bytes()


class TestOrientationModelFallback:
    """Without the model, orientation is judged by recognition alone."""

    def test_warns_once_and_falls_back(self, model_file, monkeypatch, caplog):
        def offline(url, timeout):
            raise OSError('Network is unreachable')

        monkeypatch.setattr(rapidocr_models, '_urlopen', offline)
        monkeypatch.setattr(rapidocr_models, '_orientation_model_paths', {})
        monkeypatch.setattr(rapidocr_engine, '_thread_engines', threading.local())
        with caplog.at_level('WARNING'):
            assert rapidocr_engine._orientation_model() is None
            assert rapidocr_engine._orientation_model() is None
        warnings = [r for r in caplog.records if 'orientation model' in r.message]
        assert len(warnings) == 1

    @pytest.mark.parametrize(
        'scores, lines_read',
        [
            # Upright, then turned over
            ([0.55, 0.9], [4, 4]),
            # The first lines are not clear
            ([0.6, 0.7, 0.55, 0.9], [4, 4, 10, 10]),
        ],
    )
    def test_get_orientation_uses_recognition(
        self, monkeypatch, tmp_path, scores, lines_read
    ):
        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (2550, 3300), 255).save(image, dpi=(300, 300))
        quads = TestOrientation.page(False, 12)
        result = type('Result', (), {'boxes': quads})()
        monkeypatch.setattr(
            rapidocr_ocr, '_engine_for', lambda options: lambda img, **kw: result
        )
        monkeypatch.setattr(rapidocr_ocr, '_orientation_model', lambda model_dir: None)
        read = []

        def mean_rec_score(engine, crops):
            read.append(len(crops))
            return scores[len(read) - 1]

        monkeypatch.setattr(rapidocr_engine, '_mean_rec_score', mean_rec_score)
        found = rapidocr_ocr.RapidOcrEngine.get_orientation(image, _options())
        assert found == (180, pytest.approx(35))
        assert read == lines_read

    def test_model_skips_recognition(self, monkeypatch, tmp_path):
        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (3300, 2550), 255).save(image, dpi=(300, 300))
        quads = TestOrientation.page(True, 20)
        result = type('Result', (), {'boxes': quads})()
        monkeypatch.setattr(
            rapidocr_ocr, '_engine_for', lambda options: lambda img, **kw: result
        )
        monkeypatch.setattr(
            rapidocr_ocr,
            '_orientation_model',
            lambda model_dir: lambda img: _direction(270, 0.9),
        )

        def no_recognition(engine, crops):
            raise AssertionError("recognition should not run")

        monkeypatch.setattr(rapidocr_engine, '_mean_rec_score', no_recognition)
        found = rapidocr_ocr.RapidOcrEngine.get_orientation(image, _options())
        assert found.angle == 270
        assert found.confidence >= 14

    def test_upright_page_skips_detection(self, monkeypatch, tmp_path):
        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (2550, 3300), 255).save(image, dpi=(300, 300))
        monkeypatch.setattr(
            rapidocr_ocr,
            '_orientation_model',
            lambda model_dir: lambda img: _direction(0, 0.9),
        )

        def no_engine(options):
            raise AssertionError("RapidOCR should not be needed")

        monkeypatch.setattr(rapidocr_ocr, '_engine_for', no_engine)
        found = rapidocr_ocr.RapidOcrEngine.get_orientation(image, _options())
        assert found.angle == 0
        assert found.confidence >= 14


def _orientation_model_or_skip():
    path = rapidocr_models.find_orientation_model()
    if path is None:
        try:
            path = rapidocr_models.download_orientation_model(timeout=20)
        except MissingDependencyError as e:
            pytest.skip(f"orientation model unavailable: {e}")
    return rapidocr_orientation.DocOrientationModel(path)


@needs_rapidocr
class TestDocOrientationModelLive:
    @pytest.mark.parametrize('turn', [0, 90, 180, 270])
    def test_class_mapping(self, resources, tmp_path, turn):
        """The model's classes are Tesseract OSD's "Orientation in degrees"."""
        from PIL import Image

        model = _orientation_model_or_skip()
        # Page 1 of cardinal.pdf is upright
        png = _rasterize(resources / 'cardinal.pdf', tmp_path / 'page.png')
        with Image.open(png) as page:
            # PIL turns counterclockwise, so the content is turned clockwise
            # by 360 - turn
            result = model(page.rotate(turn, expand=True))
        assert result.angle == (360 - turn) % 360
        assert result.probability > 0.5


class TestOrientationWithTesseract:
    """RapidOCR helps Tesseract to judge page orientation, if it is installed."""

    @staticmethod
    def _options(*args):
        from ocrmypdf.cli import get_options_and_plugins

        return get_options_and_plugins(args=[*args, 'in.pdf', 'out.pdf'])[0]

    @pytest.fixture
    def page(self, tmp_path):
        from PIL import Image

        image = tmp_path / 'page.png'
        Image.new('L', (3300, 2550), 255).save(image, dpi=(300, 300))
        return image

    @pytest.fixture
    def answers(self, monkeypatch):
        """What each judge of page orientation answers, and which were asked."""
        answers = {
            'model': (0, 0.25),
            'tesseract': (0, 0.0),
            'lines': (0, 0.0),
            'asked': [],
        }

        def answer(judge, kind=OrientationConfidence):
            answers['asked'].append(judge)
            return kind(*answers[judge])

        monkeypatch.setattr(rapidocr_ocr, '_import_rapidocr', lambda: None)
        monkeypatch.setattr(
            rapidocr_ocr,
            '_orientation_model',
            lambda model_dir: lambda image: answer('model', _direction),
        )
        monkeypatch.setattr(
            rapidocr_ocr.RapidOcrEngine,
            'get_orientation',
            staticmethod(lambda input_file, options: answer('lines')),
        )
        monkeypatch.setattr(
            tesseract, 'get_orientation', lambda *args, **kwargs: answer('tesseract')
        )
        return answers

    def test_upright_page_needs_only_the_model(self, page, answers):
        answers.update(model=(0, 0.9), tesseract=(180, 20.0))
        found = TesseractOcrEngine.get_orientation(page, self._options())
        assert found.angle == 0
        assert found.confidence == pytest.approx(26)
        assert answers['asked'] == ['model']

    @pytest.mark.parametrize(
        'model, by_tesseract, expected',
        [
            pytest.param((90, 0.9), (90, 6.0), (90, 32.0), id='agree'),
            pytest.param((90, 0.9), (270, 6.0), (270, 6.0), id='disagree'),
            pytest.param((90, 0.9), (270, 20.0), (270, 20.0), id='tesseract sure'),
            pytest.param((0, 0.7), (180, 20.0), (180, 20.0), id='not sure of upright'),
            pytest.param((0, 0.7), (0, 6.0), (0, 24.0), id='agree on upright'),
        ],
    )
    def test_turned_page_needs_both(self, page, answers, model, by_tesseract, expected):
        answers.update(model=model, tesseract=by_tesseract, lines=(90, 30.0))
        found = TesseractOcrEngine.get_orientation(page, self._options())
        assert found == pytest.approx(expected)
        assert answers['asked'] == ['model', 'tesseract']

    @pytest.mark.parametrize(
        'by_tesseract, by_lines, expected',
        [
            pytest.param((0, 0.0), (270, 25.0), (270, 25.0), id='no answer'),
            pytest.param((90, 1.5), (270, 25.0), (270, 25.0), id='guess'),
            pytest.param((270, 1.5), (0, 0.0), (270, 1.5), id='no lines'),
        ],
    )
    def test_lines_decide_if_tesseract_cannot(
        self, page, answers, by_tesseract, by_lines, expected
    ):
        answers.update(model=(270, 0.9), tesseract=by_tesseract, lines=by_lines)
        found = TesseractOcrEngine.get_orientation(page, self._options())
        assert found == expected
        assert answers['asked'] == ['model', 'tesseract', 'lines']

    def test_tesseract_alone_if_selected(self, page, answers):
        answers.update(model=(0, 0.9), tesseract=(270, 1.5))
        options = self._options('--ocr-engine', 'tesseract')
        assert TesseractOcrEngine.get_orientation(page, options) == (270, 1.5)
        assert answers['asked'] == ['tesseract']

    def test_tesseract_alone_if_not_installed(self, page, answers, monkeypatch, caplog):
        def missing():
            raise MissingDependencyError("not installed")

        monkeypatch.setattr(rapidocr_ocr, '_import_rapidocr', missing)
        answers['tesseract'] = (270, 1.5)
        found = TesseractOcrEngine.get_orientation(page, self._options())
        assert found == (270, 1.5)
        assert answers['asked'] == ['tesseract']
        assert not caplog.records

    def test_tesseract_alone_without_the_model(self, page, answers, monkeypatch):
        monkeypatch.setattr(rapidocr_ocr, '_orientation_model', lambda model_dir: None)
        answers['tesseract'] = (270, 1.5)
        found = TesseractOcrEngine.get_orientation(page, self._options())
        assert found == (270, 1.5)
        assert answers['asked'] == ['tesseract']

    def test_lines_cannot_be_found(self, page, answers, monkeypatch, caplog):
        def broken(input_file, options):
            raise MissingDependencyError("could not load its model")

        monkeypatch.setattr(
            rapidocr_ocr.RapidOcrEngine, 'get_orientation', staticmethod(broken)
        )
        answers.update(model=(270, 0.9), tesseract=(270, 1.5))
        found = TesseractOcrEngine.get_orientation(page, self._options())
        assert found == (270, 1.5)
        assert 'could not load its model' in caplog.text

    def test_language_rapidocr_cannot_read(self, page, monkeypatch):
        configs = []
        result = type('Result', (), {'boxes': TestOrientation.page(True, 20)})()

        def get_engine(config):
            configs.append(config)
            return lambda img, **kw: result

        monkeypatch.setattr(rapidocr_ocr, '_import_rapidocr', lambda: None)
        monkeypatch.setattr(rapidocr_ocr, '_get_engine', get_engine)
        monkeypatch.setattr(
            rapidocr_ocr,
            '_orientation_model',
            lambda model_dir: lambda img: _direction(270, 0.9),
        )
        monkeypatch.setattr(
            tesseract,
            'get_orientation',
            lambda *args, **kwargs: OrientationConfidence(0, 0.0),
        )
        found = TesseractOcrEngine.get_orientation(page, self._options('-l', 'heb'))
        assert found.angle == 270
        assert found.confidence >= 14
        assert [c.rec for c in configs] == [rec_model_for_languages(['eng'])]

    @needs_rapidocr
    @pytest.mark.parametrize('dpi', [75, 150])
    @pytest.mark.parametrize('turn', [0, 90, 180, 270])
    def test_live(self, resources, tmp_path, turn, dpi):
        from PIL import Image

        _orientation_model_or_skip()
        png = _rasterize(resources / 'cardinal.pdf', tmp_path / 'page.png')
        turned = tmp_path / 'turned.png'
        with Image.open(png) as page:
            page.thumbnail((11 * dpi, 11 * dpi))
            page.rotate(turn, expand=True).save(turned, dpi=(dpi, dpi))
        found = TesseractOcrEngine.get_orientation(turned, self._options())
        assert found.angle == (360 - turn) % 360
        assert found.confidence >= 14


class TestDownloadCommand:
    """Models can be fetched in advance, e.g. while building a container."""

    @pytest.fixture
    def fetched(self, monkeypatch, tmp_path):
        configs = []
        monkeypatch.setattr(
            rapidocr_ocr,
            'download_orientation_model',
            lambda model_dir=None: tmp_path / 'm.onnx',
        )
        monkeypatch.setattr(rapidocr_ocr, '_create_engine', configs.append)
        return configs

    def test_orientation_model_only(self, fetched, capsys):
        assert rapidocr_ocr.main(['download']) == 0
        assert fetched == []
        assert 'm.onnx' in capsys.readouterr().out

    def test_languages(self, fetched):
        assert rapidocr_ocr.main(['download', 'kor', 'rus+ukr']) == 0
        assert [c.rec.lang_type for c in fetched] == ['korean', 'eslav', 'eslav']

    def test_bad_language(self, fetched, capsys):
        assert rapidocr_ocr.main(['download', 'xyz']) != 0
        assert 'xyz' in capsys.readouterr().err

    def test_failed_download(self, monkeypatch, capsys):
        def offline(model_dir=None):
            raise MissingDependencyError("Could not download the model")

        monkeypatch.setattr(rapidocr_ocr, 'download_orientation_model', offline)
        assert rapidocr_ocr.main(['download']) == MissingDependencyError.exit_code
        assert 'Could not download' in capsys.readouterr().err

    def test_runs_as_module(self):
        result = subprocess.run(
            [sys.executable, '-m', 'ocrmypdf.builtin_plugins.rapidocr_ocr', '--help'],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert 'download' in result.stdout


class TestModelDir:
    """Models can be kept in a directory of the user's choosing."""

    @pytest.fixture(autouse=True)
    def no_env(self, monkeypatch):
        monkeypatch.delenv(rapidocr_ocr.MODEL_DIR_ENV, raising=False)

    def test_default_is_rapidocr_package(self):
        assert _options().rapidocr.model_dir is None

    def test_cli(self, tmp_path):
        options = _options('--rapidocr-model-dir', str(tmp_path))
        assert options.rapidocr.model_dir == tmp_path

    def test_environment(self, monkeypatch, tmp_path):
        monkeypatch.setenv(rapidocr_ocr.MODEL_DIR_ENV, str(tmp_path))
        assert _options().rapidocr.model_dir == tmp_path

    def test_cli_overrides_environment(self, monkeypatch, tmp_path):
        monkeypatch.setenv(rapidocr_ocr.MODEL_DIR_ENV, str(tmp_path / 'env'))
        options = _options('--rapidocr-model-dir', str(tmp_path / 'cli'))
        assert options.rapidocr.model_dir == tmp_path / 'cli'

    def test_api(self, tmp_path):
        from ocrmypdf.api import create_options, setup_plugin_infrastructure
        from ocrmypdf.cli import get_parser

        setup_plugin_infrastructure()
        options = create_options(
            input_file='in.pdf',
            output_file='out.pdf',
            parser=get_parser(),
            ocr_engine='rapidocr',
            rapidocr_model_dir=tmp_path,
        )
        assert options.rapidocr.model_dir == tmp_path

    def test_must_be_a_directory(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rapidocr_ocr, '_import_rapidocr', lambda: None)
        not_a_dir = tmp_path / 'file'
        not_a_dir.write_text('')
        with pytest.raises(BadArgsError, match="directory"):
            rapidocr_ocr.check_options(_options('--rapidocr-model-dir', str(not_a_dir)))

    def test_need_not_exist_yet(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rapidocr_ocr, '_import_rapidocr', lambda: None)
        rapidocr_ocr.check_options(
            _options('--rapidocr-model-dir', str(tmp_path / 'new'))
        )

    def test_passed_to_rapidocr(self, fake_rapidocr, tmp_path):
        rapidocr_ocr._engine_for(_options('--rapidocr-model-dir', str(tmp_path)))
        assert fake_rapidocr.created[0]['Global.model_root_dir'] == str(tmp_path)

    def test_rapidocr_default_left_alone(self, fake_rapidocr):
        rapidocr_ocr._engine_for(_options())
        assert 'Global.model_root_dir' not in fake_rapidocr.created[0]

    def test_orientation_model_dirs(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rapidocr_models, '_user_cache_dir', lambda: tmp_path / 'c')
        assert rapidocr_models.orientation_model_dirs(tmp_path / 'm') == [
            tmp_path / 'm',
            tmp_path / 'c',
        ]

    def test_orientation_model_stored_there(self, monkeypatch, tmp_path):
        import hashlib

        content = _model_bytes()
        monkeypatch.setattr(
            rapidocr_models,
            'ORIENTATION_MODEL',
            rapidocr_models.ModelFile(
                filename='doc_ori.onnx',
                url='https://example.invalid/inference.onnx',
                size=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
            ),
        )
        monkeypatch.setattr(rapidocr_models, '_user_cache_dir', lambda: tmp_path / 'c')
        monkeypatch.setattr(
            rapidocr_models, '_urlopen', lambda url, timeout: _Response(content)
        )
        path = rapidocr_models.download_orientation_model(tmp_path / 'm')
        assert path == tmp_path / 'm' / 'doc_ori.onnx'

    def test_orientation_model_found_per_directory(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rapidocr_models, '_orientation_model_paths', {})
        monkeypatch.setattr(
            rapidocr_models,
            'download_orientation_model',
            lambda model_dir=None: (model_dir or tmp_path) / 'doc_ori.onnx',
        )
        a = rapidocr_models._orientation_model_path(tmp_path / 'a')
        b = rapidocr_models._orientation_model_path(tmp_path / 'b')
        assert (a, b) == (
            tmp_path / 'a' / 'doc_ori.onnx',
            tmp_path / 'b' / 'doc_ori.onnx',
        )

    def test_download_command(self, monkeypatch, tmp_path):
        stored = []
        configs = []
        monkeypatch.setattr(
            rapidocr_ocr,
            'download_orientation_model',
            lambda model_dir=None: stored.append(model_dir) or tmp_path / 'm.onnx',
        )
        monkeypatch.setattr(rapidocr_ocr, '_create_engine', configs.append)
        assert rapidocr_ocr.main(['download', '--model-dir', str(tmp_path), 'kor']) == 0
        assert stored == [tmp_path]
        assert [c.model_dir for c in configs] == [tmp_path]

    def test_download_command_environment(self, monkeypatch, tmp_path):
        stored = []
        configs = []
        monkeypatch.setenv(rapidocr_ocr.MODEL_DIR_ENV, str(tmp_path))
        monkeypatch.setattr(
            rapidocr_ocr,
            'download_orientation_model',
            lambda model_dir=None: stored.append(model_dir) or tmp_path / 'm.onnx',
        )
        monkeypatch.setattr(rapidocr_ocr, '_create_engine', configs.append)
        assert rapidocr_ocr.main(['download']) == 0
        assert stored == [tmp_path]
        assert [c.model_dir for c in configs] == [tmp_path]

    def test_download_command_fetches_bundled_models(self, monkeypatch, tmp_path):
        # A model directory starts empty, so the models RapidOCR bundles in its
        # package must be fetched into it too
        configs = []
        monkeypatch.setattr(
            rapidocr_ocr,
            'download_orientation_model',
            lambda model_dir=None: tmp_path / 'm.onnx',
        )
        monkeypatch.setattr(rapidocr_ocr, '_create_engine', configs.append)
        assert rapidocr_ocr.main(['download', '--model-dir', str(tmp_path)]) == 0
        assert [(c.rec, c.model_dir) for c in configs] == [
            (rec_model_for_languages(['eng']), tmp_path)
        ]
