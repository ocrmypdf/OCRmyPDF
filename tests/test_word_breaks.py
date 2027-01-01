# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for taking word breaks from an OCR engine's plain text."""

from __future__ import annotations

import pytest

from ocrmypdf.hocrtransform import BoundingBox, OcrClass, OcrElement
from ocrmypdf.hocrtransform.word_breaks import apply_word_breaks


def make_page(*lines: list[str]) -> OcrElement:
    """A page with a line of words, 40 wide and 25 apart, for each list."""
    return OcrElement(
        ocr_class=OcrClass.PAGE,
        bbox=BoundingBox(0, 0, 1000, 1000),
        children=[
            OcrElement(
                ocr_class=OcrClass.LINE,
                bbox=BoundingBox(0, 50 * row, 1000, 50 * row + 30),
                children=[
                    OcrElement(
                        ocr_class=OcrClass.WORD,
                        text=word,
                        bbox=BoundingBox(65 * n, 50 * row, 65 * n + 40, 50 * row + 30),
                        confidence=0.9,
                    )
                    for n, word in enumerate(words)
                ],
            )
            for row, words in enumerate(lines)
        ],
    )


def words_of(page: OcrElement) -> list[list[str]]:
    return [[word.text for word in line.children] for line in page.lines]


@pytest.mark.parametrize(
    ('words', 'text', 'expected'),
    [
        (['오늘', '날', '씨', '가'], '오늘 날씨가', ['오늘', '날씨가']),
        (['지도', '456', '!'], '지도 456 !', ['지도', '456', '!']),
        (['만나요', '.'], '만나요.', ['만나요.']),
        (['(', '서울', ')', '시청'], '(서울) 시청', ['(서울)', '시청']),
        (['2026', '년', '12', '월'], '2026년 12월', ['2026년', '12월']),
        # Only words with Hangul are joined
        (['e', '-', 'mail'], 'e-mail', ['e', '-', 'mail']),
        (['東京', '都'], '東京都', ['東京', '都']),
    ],
)
def test_divided_words_are_joined(words, text, expected):
    page = make_page(words)
    apply_word_breaks(page, text)
    assert words_of(page) == [expected]


def test_joined_word_covers_its_pieces():
    page = make_page(['오늘', '날', '씨가'])
    page.lines[0].children[1].confidence = 0.6
    apply_word_breaks(page, '오늘 날씨가')
    _, word = page.lines[0].children
    assert (word.bbox.left, word.bbox.right) == (65, 170)
    # The mean over its characters
    assert word.confidence == pytest.approx(0.8)


def test_confidence_of_joined_word_is_optional():
    page = make_page(['날', '씨가'])
    page.lines[0].children[0].confidence = None
    apply_word_breaks(page, '날씨가')
    assert page.lines[0].children[0].confidence == 0.9


def test_lines_are_matched_by_their_characters():
    """Blank lines, page breaks and lines that differ do not upset the others."""
    page = make_page(['날', '씨'], ['고', '침'], ['서', '울'], ['날', '씨'])
    apply_word_breaks(page, '날씨\n\n다른 줄\n서울\n날 씨\n\f')
    assert words_of(page) == [['날씨'], ['고', '침'], ['서울'], ['날', '씨']]


def test_decomposed_text_matches():
    """HOCR text is normalized, and the plain text may not be."""
    page = make_page(['날', '씨'])
    apply_word_breaks(page, '\u1102\u1161\u11af\u110a\u1175')
    assert words_of(page) == [['날씨']]


@pytest.mark.parametrize(
    ('words', 'text', 'expected'),
    [
        # Deliberate spaces in scripts without them
        (['地', '图', '地图'], '地图 地图', [False, True, None]),
        (['東京', '都', '新宿'], '東京都 新宿', [False, True, None]),
        # Words of other scripts and punctuation among them. The comma of the
        # hOCR was normalized.
        (['使用', 'Python', '语言'], '使用Python语言', [False, False, None]),
        (['使用', 'Python', '语言'], '使用 Python 语言', [True, True, None]),
        (['很好', ',', '我们'], '很好，我们', [False, False, None]),
        # Elsewhere the renderer's own rules are kept
        (['Hello', ',', 'world'], 'Hello, world', [None, None, None]),
        (['地图', 'Hello', 'world'], '地图Hello world', [False, None, None]),
        # A joined word keeps its separation from the next
        (['서', '울', '大', '韓'], '서울 大韓', [True, False, None]),
        # Lines that are not in the text
        (['地', '图'], '地圖', [None, None]),
    ],
)
def test_spaces_around_unspaced_scripts(words, text, expected):
    page = make_page(words)
    apply_word_breaks(page, text)
    assert [word.space_after for word in page.lines[0].children] == expected
