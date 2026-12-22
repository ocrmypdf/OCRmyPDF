# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import shutil

import pytest

from ocrmypdf import quality as qual

needs_wordlists = pytest.mark.skipif(
    not (shutil.which('combine_tessdata') and shutil.which('dawg2wordlist')),
    reason="needs Tesseract's combine_tessdata and dawg2wordlist",
)


def test_quality_measurement():
    with pytest.warns(DeprecationWarning, match="OcrQualityDictionary"):
        oqd = qual.OcrQualityDictionary(
            wordlist=["words", "words", "quick", "brown", "fox", "dog", "lazy"]
        )
    assert len(oqd.dictionary) == 6  # 6 unique

    assert (
        oqd.measure_words_matched("The quick brown fox jumps quickly over the lazy dog")
        == 0.5
    )
    assert oqd.measure_words_matched("12345 10% _f  7fox -brown   | words") == 1.0

    assert oqd.measure_words_matched("quick quick quick") == 1.0


def test_plausibility_api_is_public():
    for name in (
        'BetaPrior',
        'Classification',
        'Evidence',
        'Ruling',
        'Scorer',
        'Verdict',
        'assess',
    ):
        assert name in qual.__all__
        assert hasattr(qual, name)


PROSE = """\
The committee reviewed the proposal and approved
a budget of $12,500.00 for the first phase. Work
is expected to begin in the spring, with a report
due by the end of June. Members asked that the
final design include accessible entrances."""


@needs_wordlists
def test_assess_text():
    assert qual.assess(PROSE, languages=['eng']).verdict is qual.Verdict.TEXT


@needs_wordlists
def test_assess_garbage():
    garbage = '\n'.join(
        'Xqv zbkrt wpjl mnxqy ghtqz frpwq lkjvb Qzrt vbnx' for _ in range(5)
    )
    assert qual.assess(garbage, languages=['eng']).verdict is qual.Verdict.NOT_TEXT
