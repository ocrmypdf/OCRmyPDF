# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""RapidOCR's words take the mean confidence of their own characters.

RapidOCR scores each character, indexed by position in the line, spaces
included, but pairs its words with the first of those scores in turn.
"""

from __future__ import annotations

import importlib.util

import pytest

from ocrmypdf.builtin_plugins.rapidocr_ocr import RapidOcrEngine
from ocrmypdf.exceptions import MissingDependencyError
from ocrmypdf.rapidocr import engine as rapidocr_engine
from ocrmypdf.rapidocr.languages import rec_model_for_languages
from ocrmypdf.rapidocr.words import word_confidences

needs_rapidocr = pytest.mark.skipif(
    importlib.util.find_spec('rapidocr') is None, reason="rapidocr not installed"
)


def test_word_confidence_is_the_mean_of_its_characters():
    text = 'Total due l0O1Il $12.50'
    confs = [0.99] * len(text)
    for i in range(text.index('l0O1Il'), text.index('l0O1Il') + 6):
        confs[i] = 0.6
    confs[text.index('$')] = 0.8
    words = [list(w) for w in text.split()]
    assert word_confidences(text, words, confs, per_char=False) == [
        pytest.approx(0.99),
        pytest.approx(0.99),
        pytest.approx(0.6),
        pytest.approx((0.8 + 5 * 0.99) / 6),
    ]


def test_words_split_within_a_token_take_their_own_characters():
    """RapidOCR also splits words at wide gaps between characters."""
    text = 'ab cdef'
    confs = [0.1, 0.2, 0.9, 0.3, 0.4, 0.5, 0.6]
    words = [['a', 'b'], ['c', 'd'], ['e', 'f']]
    assert word_confidences(text, words, confs, per_char=False) == [
        pytest.approx(0.15),
        pytest.approx(0.35),
        pytest.approx(0.55),
    ]


def test_mixed_lines_have_one_confidence_per_character():
    """In lines with CJK, each character is a word of its own."""
    text = '中文 ab'
    confs = [0.5, 0.6, 0.9, 0.7, 0.8]
    words = [['中', '文'], ['a', 'b']]
    assert word_confidences(text, words, confs, per_char=True) == [
        0.5,
        0.6,
        0.7,
        0.8,
    ]


def test_mismatched_characters_are_refused():
    with pytest.raises(ValueError):
        word_confidences('ab', [['a', 'c']], [0.5, 0.5], per_char=False)


def test_rapidocr_has_a_confidence_profile():
    assert RapidOcrEngine.confidence_profile() == 'rapidocr'


@needs_rapidocr
class TestWordBoxCalculator:
    @pytest.fixture
    def calculator(self):
        return rapidocr_engine.word_box_calculator()

    @staticmethod
    def _word_info(text, words, types, confs):
        from rapidocr.ch_ppocr_rec.typings import WordInfo

        positions = iter(i for i, c in enumerate(text) if not c.isspace())
        cols = [[next(positions) * 4 for _ in word] for word in words]
        return WordInfo(
            words=words,
            word_cols=cols,
            word_types=types,
            line_txt_len=len(text) * 4 + 4,
            confs=confs,
        )

    @staticmethod
    def _box():
        import numpy as np

        return np.array([[0, 0], [100, 0], [100, 20], [0, 20]])

    def test_words(self, calculator):
        from rapidocr.ch_ppocr_rec.typings import WordType

        text = 'Total due l0O1Il'
        confs = [0.99] * len(text)
        for i in range(text.index('l0O1Il'), len(text)):
            confs[i] = 0.6
        words = [list(w) for w in text.split()]
        info = self._word_info(text, words, [WordType.EN_NUM] * 3, confs)
        contents, boxes, scores = calculator.cal_ocr_word_box(text, self._box(), info)
        assert contents == ['Total', 'due', 'l0O1Il']
        assert len(boxes) == 3
        assert scores == [
            pytest.approx(0.99),
            pytest.approx(0.99),
            pytest.approx(0.6),
        ]

    def test_mixed_line_skips_the_space(self, calculator):
        from rapidocr.ch_ppocr_rec.typings import WordType

        text = '中文 ab'
        info = self._word_info(
            text,
            [['中'], ['文'], ['a', 'b']],
            [WordType.CN, WordType.CN, WordType.EN_NUM],
            [0.5, 0.6, 0.9, 0.7, 0.8],
        )
        contents, _boxes, scores = calculator.cal_ocr_word_box(text, self._box(), info)
        assert contents == ['中', '文', 'a', 'b']
        assert scores == [0.5, 0.6, 0.7, 0.8]

    def test_unmatched_characters_take_the_line_mean(self, calculator):
        from rapidocr.ch_ppocr_rec.typings import WordType

        text = 'ab cd'
        info = self._word_info(
            text,
            [['a', 'b'], ['c', 'x']],
            [WordType.EN_NUM] * 2,
            [0.2, 0.4, 0.9, 0.6, 0.8],
        )
        _contents, _boxes, scores = calculator.cal_ocr_word_box(text, self._box(), info)
        assert scores == [pytest.approx(0.5), pytest.approx(0.5)]

    def test_engines_use_it(self):
        config = rapidocr_engine.EngineConfig(2000, rec_model_for_languages(['eng']))
        try:
            engine = rapidocr_engine._create_engine(config)
        except MissingDependencyError as e:
            pytest.skip(str(e))
        assert isinstance(
            engine.cal_rec_boxes, type(rapidocr_engine.word_box_calculator())
        )
