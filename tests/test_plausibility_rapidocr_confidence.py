# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Per-word confidences for RapidOCR output in the plausibility corpus."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

RUNNER = Path(__file__).parent.parent / 'misc' / 'plausibility' / 'rapidocr_run.py'


@pytest.fixture(scope='module')
def runner():
    """Import the corpus's RapidOCR runner by path; it is a script."""
    spec = importlib.util.spec_from_file_location('rapidocr_run_under_test', RUNNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_word_confidence_is_the_mean_of_its_characters(runner):
    text = 'Total due l0O1Il $12.50'
    confs = [0.99] * len(text)
    for i in range(text.index('l0O1Il'), text.index('l0O1Il') + 6):
        confs[i] = 0.6
    confs[text.index('$')] = 0.8
    words = [list(w) for w in text.split()]
    assert runner.word_confidences(text, words, confs, per_char=False) == [
        pytest.approx(0.99),
        pytest.approx(0.99),
        pytest.approx(0.6),
        pytest.approx((0.8 + 5 * 0.99) / 6),
    ]


def test_words_split_within_a_token_take_their_own_characters(runner):
    """RapidOCR also splits words at wide gaps between characters."""
    text = 'ab cdef'
    confs = [0.1, 0.2, 0.9, 0.3, 0.4, 0.5, 0.6]
    words = [['a', 'b'], ['c', 'd'], ['e', 'f']]
    assert runner.word_confidences(text, words, confs, per_char=False) == [
        pytest.approx(0.15),
        pytest.approx(0.35),
        pytest.approx(0.55),
    ]


def test_mixed_lines_have_one_confidence_per_character(runner):
    """In lines with CJK, each character is a word of its own."""
    text = '中文 ab'
    confs = [0.5, 0.6, 0.9, 0.7, 0.8]
    words = [['中', '文'], ['a', 'b']]
    assert runner.word_confidences(text, words, confs, per_char=True) == [
        0.5,
        0.6,
        0.7,
        0.8,
    ]


def test_mismatched_characters_are_refused(runner):
    with pytest.raises(ValueError):
        runner.word_confidences('ab', [['a', 'c']], [0.5, 0.5], per_char=False)
