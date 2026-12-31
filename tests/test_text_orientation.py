# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Test the page orientation found by reading the page."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PIL import Image

from ocrmypdf._defaults import DEFAULT_ROTATE_PAGES_THRESHOLD
from ocrmypdf._exec import tesseract
from ocrmypdf._text_orientation import MAX_CONFIDENCE, orientation_from_text
from ocrmypdf.builtin_plugins.tesseract_ocr import TesseractOcrEngine
from ocrmypdf.models.ocr_element import BoundingBox, OcrElement
from ocrmypdf.pluginspec import OrientationConfidence

WIDE = BoundingBox(0, 0, 800, 40)
TALL = BoundingBox(0, 0, 40, 800)

TEXT = [
    'The quick brown fox jumps',
    'over the lazy dog and then',
    'takes another long nap',
]
#: What Tesseract makes of text that is the wrong way up
GARBLED = ['OL|} sdwnf xoj uMOIg', 'aq] JaAo Zop Azey', '9% ‘0£ des']


def make_page(texts, bbox=WIDE, *, textangle=None, confidence=0.9):
    def words(text):
        return [
            OcrElement(ocr_class='ocrx_word', text=word, confidence=confidence)
            for word in text.split()
        ]

    return OcrElement(
        ocr_class='ocr_page',
        children=[
            OcrElement(
                ocr_class='ocr_line',
                bbox=bbox,
                textangle=textangle,
                children=words(text),
            )
            for text in texts
        ],
    )


def garbled(bbox=WIDE):
    return make_page(GARBLED, bbox, confidence=0.3)


@pytest.mark.parametrize(
    'as_is, upside_down, angle',
    [
        (make_page(TEXT), garbled(), 0),
        (garbled(), make_page(TEXT), 180),
        # Tesseract reads text that runs downward, but takes it for upright
        # text in vertical writing
        (make_page(TEXT, TALL), garbled(TALL), 90),
        (garbled(TALL), make_page(TEXT, TALL), 270),
        # Text that runs upward is sometimes read too
        (make_page(TEXT, TALL, textangle=90), garbled(TALL), 270),
        (make_page(TEXT, TALL, textangle=90), make_page(TEXT, TALL), 270),
    ],
)
def test_orientation(as_is, upside_down, angle):
    found = orientation_from_text(as_is, upside_down)
    assert found.angle == angle
    assert DEFAULT_ROTATE_PAGES_THRESHOLD < found.confidence <= MAX_CONFIDENCE


@pytest.mark.parametrize(
    'upside_down',
    [
        make_page([]),
        make_page(['A long caption that was printed in the margin of the page only']),
        make_page(['Three', 'short', 'words']),
        make_page(['10 611 86 19 906 1961 8 of it', 'a1b2c3d4 e5f6g7h8 9i'] * 20),
        make_page(TEXT, confidence=0.5),
    ],
    ids=['nothing', 'one-line', 'few-letters', 'numbers', 'not-confident'],
)
def test_too_little_text(upside_down):
    found = orientation_from_text(garbled(), upside_down)
    assert found.confidence < DEFAULT_ROTATE_PAGES_THRESHOLD


def test_conflicting_text():
    found = orientation_from_text(make_page(TEXT), make_page(TEXT + TEXT[:2]))
    assert found.confidence < DEFAULT_ROTATE_PAGES_THRESHOLD


def test_mostly_unreadable():
    # If the page is in a language that Tesseract was not told to expect, some
    # of its words seem to be readable the wrong way up
    page = make_page(TEXT)
    page.children += make_page(TEXT * 4, confidence=0.3).children
    found = orientation_from_text(garbled(), page)
    assert found.confidence < DEFAULT_ROTATE_PAGES_THRESHOLD


@pytest.mark.parametrize(
    'text',
    ['一 員 として 、 社会 保障 を 受ける', '人人 生 而 自由 , 在 尊严 和 权利 上'],
)
def test_chinese_and_japanese(text):
    page = make_page([text] * 10)
    assert orientation_from_text(garbled(), page).angle == 180
    # Vertical writing looks the same as sideways text, so it says nothing
    page = make_page([text] * 10 + TEXT, TALL)
    assert orientation_from_text(page, garbled(TALL)).confidence == 0


def _options(**kwargs):
    return SimpleNamespace(
        languages=['eng'],
        rotate_pages_threshold=DEFAULT_ROTATE_PAGES_THRESHOLD,
        tesseract=SimpleNamespace(
            oem=None, non_ocr_timeout=180.0, omp_thread_limit=None
        ),
        **kwargs,
    )


class TestTesseractEngine:
    @pytest.fixture
    def page(self, resources, tmp_path):
        """Part of a page, not enough text for Tesseract's orientation detection."""
        image = tmp_path / 'page.png'
        with Image.open(resources / 'typewriter.png') as im:
            page = im.convert('L').reduce(2)
        page.crop((0, 0, page.width, 860)).save(image, dpi=(150, 150))
        return image

    @pytest.fixture
    def detected(self, monkeypatch):
        """Replace Tesseract's orientation detection, and record page reading."""
        found = SimpleNamespace(result=OrientationConfidence(90, 5.0), read=[])

        def read_page(image, *args, **kwargs):
            found.read.append(image)

        monkeypatch.setattr(tesseract, 'get_orientation', lambda *a, **k: found.result)
        monkeypatch.setattr(tesseract, 'read_page', read_page)
        return found

    @pytest.mark.parametrize('angle', [0, 90, 180, 270])
    def test_unsure_detection(self, page, angle):
        if angle:
            with Image.open(page) as im:
                turned = im.transpose(getattr(Image.Transpose, f'ROTATE_{360 - angle}'))
            turned.save(page, dpi=(150, 150))

        detected = tesseract.get_orientation(page, None, 180.0)
        assert detected.confidence < DEFAULT_ROTATE_PAGES_THRESHOLD

        found = TesseractOcrEngine.get_orientation(page, _options())
        assert found.angle == angle
        assert found.confidence > DEFAULT_ROTATE_PAGES_THRESHOLD
        assert list(page.parent.iterdir()) == [page], "Left files behind"

    @pytest.mark.parametrize(
        'confidence, threshold', [(14.0, 14.0), (5.0, 4.0), (5.0, 99.0)]
    )
    def test_reading_not_needed(self, page, detected, confidence, threshold):
        # Sure enough already, or reading could not reach the threshold
        detected.result = OrientationConfidence(90, confidence)
        options = _options()
        options.rotate_pages_threshold = threshold
        found = TesseractOcrEngine.get_orientation(page, options)
        assert found == detected.result
        assert not detected.read

    def test_reading_fails(self, page, detected):
        found = TesseractOcrEngine.get_orientation(page, _options())
        assert found == detected.result
        assert detected.read == [page], "Expected no second try"
