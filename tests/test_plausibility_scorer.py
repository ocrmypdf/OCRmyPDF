# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""End-to-end tests of text plausibility scoring with real language data."""

from __future__ import annotations

import random
import shutil
import textwrap

import pytest

from ocrmypdf._plausibility import Verdict
from ocrmypdf._plausibility._calibration import (
    BinSpec,
    Calibration,
    CalibrationSet,
    Table,
)
from ocrmypdf._plausibility._scorer import Scorer
from ocrmypdf._plausibility._signals import Token
from ocrmypdf.hocrtransform import HocrParser

pytestmark = pytest.mark.skipif(
    not (shutil.which('combine_tessdata') and shutil.which('dawg2wordlist')),
    reason="needs Tesseract's combine_tessdata and dawg2wordlist",
)

ENGLISH = (
    "The committee reviewed the proposal on 15 March 2024 and approved a budget "
    "of $12,500.00 for the first phase. Work is expected to begin in the spring, "
    "with a progress report due by the end of June. Members asked that the final "
    "design include accessible entrances and improved lighting for the car park."
)
ENGLISH_LINES = textwrap.fill(ENGLISH, 40)

# The text layer of a PDF whose ToUnicode map is broken
BROKEN_TOUNICODE = (
    '!"#$ %&\' () "# * +-,/.1024365879,;:=<>7@?BADCFE4,92/79GF2\'HJIK,;L9MN? '
    'O :P74L4QSRT74L43>CULK<@?8HV7/CW<>7YXS79,;:Z,/74CU0[ \\@]^ _=`acbd^ eghf'
)


def _cipher(text, seed=1):
    rng = random.Random(seed)
    letters = 'abcdefghijklmnopqrstuvwxyz'
    shuffled = list(letters)
    rng.shuffle(shuffled)
    table = str.maketrans(letters + letters.upper(), ''.join(shuffled) * 2)
    return text.translate(table)


@pytest.fixture(scope='module')
def scorer():
    return Scorer(['eng'])


def test_english_prose_is_text(scorer):
    assert scorer.evidence(ENGLISH_LINES).rule().verdict is Verdict.TEXT


def test_broken_tounicode_page_is_not_text(scorer):
    page = '\n'.join([BROKEN_TOUNICODE] * 4)
    assert scorer.evidence(page).rule().verdict is Verdict.NOT_TEXT


def test_short_broken_fragment_is_only_uncertain(scorer):
    # One line is one observation: too little to estimate a fraction of lines
    # from, but classify() still rules on it as a line.
    ev = scorer.evidence(BROKEN_TOUNICODE)
    assert ev.rule().verdict is Verdict.UNCERTAIN
    assert ev.classify().verdict is Verdict.NOT_TEXT


def test_substitution_cipher_is_not_text(scorer):
    ev = scorer.evidence(_cipher(ENGLISH_LINES))
    assert ev.rule().verdict is Verdict.NOT_TEXT


def test_numeric_table_is_text(scorer):
    table = '\n'.join(
        f"{d:02d}/03/2024 INV-{1000 + d} {d * 13.37:,.2f} {d % 7 * 4.5:.1f}%"
        for d in range(1, 20)
    )
    assert scorer.evidence(table).rule().verdict is Verdict.TEXT


def test_text_in_unloaded_language_is_not_condemned(scorer):
    greek = "Η επιτροπή εξέτασε την πρόταση και ενέκρινε τον προϋπολογισμό"
    assert scorer.evidence(greek).rule().verdict is not Verdict.NOT_TEXT


def test_half_damaged_page_is_flagged(scorer):
    page = ENGLISH_LINES + '\n' + _cipher(ENGLISH_LINES)
    r = scorer.evidence(page).rule(threshold=0.8)
    assert 0.4 < r.mean < 0.75
    assert r.verdict is Verdict.NOT_TEXT


def test_signals_are_reported_separately(scorer):
    ev = scorer.evidence(ENGLISH)
    assert {'hygiene', 'shape', 'ngram', 'lexicon'} <= set(ev.signals())


def test_lines_of_hocr(scorer, resources):
    page = HocrParser(resources / 'latin.hocr').parse()
    lines = scorer.ocr_lines(page)
    assert lines
    total = sum((ev for _, ev in lines), start=scorer.empty())
    assert total.rule().verdict is Verdict.TEXT
    assert 'confidence' in total.signals()


@pytest.mark.parametrize('code', ['NL24', 'A4', 'B12', 'ISO9001'])
def test_word_signals_abstain_on_codes(scorer, code):
    llrs = scorer.token_llrs(Token(code))
    assert 'lexicon' not in llrs
    assert 'ngram' not in llrs


def test_table_of_codes_is_text(scorer):
    rows = '\n'.join(f"NL{n} {n * 2.2:.1e} {n}" for n in (2, 4, 8, 16, 24, 32))
    assert scorer.evidence(rows).rule().verdict is Verdict.TEXT


def test_text_is_scored_line_by_line(scorer):
    ev = scorer.evidence("one two\nthree four five\n\n")
    assert ev.lines == 2
    assert ev.tokens == 5


def test_tokens_are_one_line(scorer):
    assert scorer.evidence([Token('alpha'), Token('beta')]).lines == 1


def _misread(text, every=3):
    swaps = str.maketrans({'l': '1', 'e': 'c', 'h': 'b', 'o': '0', 'n': 'u'})
    out = []
    for line in text.splitlines():
        words = line.split(' ')
        out.append(
            ' '.join(
                w.translate(swaps) if i % every == 0 else w for i, w in enumerate(words)
            )
        )
    return '\n'.join(out)


def test_misreads_lower_word_accuracy(scorer):
    page = '\n'.join([ENGLISH_LINES] * 3)
    clean = scorer.evidence(page)
    misread = scorer.evidence(_misread(page))
    assert clean.accuracy().mean - misread.accuracy().mean > 0.1
    assert misread.rule().verdict is Verdict.TEXT


def test_misread_calibration_follows_the_language():
    """Each language's own misread calibration judges its words."""
    ignore = dict.fromkeys(['hygiene', 'shape', 'ngram', 'lexicon'], 0.0)
    lenient = Calibration({}, ignore)  # every signal counts for nothing
    strict = Calibration(
        {'lexicon': Table(BinSpec(-10.0, 10.0, 1.0), [-5.0] * 10 + [0.0] * 11)},
        ignore | {'lexicon': 1.0},
    )
    word = Token('qwertyzzz')  # unknown in English and French
    eng = Scorer(['eng'], misread_calibration=CalibrationSet(lenient, {'eng': strict}))
    fra = Scorer(['fra'], misread_calibration=CalibrationSet(lenient, {'eng': strict}))
    assert eng._misread_llr(word, eng.raw_scores(word)) == -5.0
    assert fra._misread_llr(word, fra.raw_scores(word)) == 0.0


def test_misread_calibration_with_several_languages_uses_best_match():
    """A word is judged by the calibration of the language it best fits."""
    pooled = Calibration({}, {})
    cals = CalibrationSet(pooled, {'eng': pooled, 'rus': pooled})
    scorer = Scorer(['eng', 'rus'], misread_calibration=cals)
    assert scorer._misread_language(Token('приветствие')) == 'rus'
    assert scorer._misread_language(Token('greetings')) == 'eng'


def test_misread_needs_a_language_that_writes_the_word():
    """A word in a script no loaded language uses says nothing about misreads."""
    rus = Scorer(['rus'])
    for word in ('PATTERN', 'qwertyzzz'):
        token = Token(word)
        assert rus._misread_llr(token, rus.raw_scores(token)) == 0.0
    token = Token('ПРИВЕТСТВИЕ')
    assert rus._misread_llr(token, rus.raw_scores(token)) != 0.0


def test_no_misread_judgement_for_languages_without_word_evidence():
    """Latin words in a Chinese document are not judged by the Chinese model."""
    zh = Scorer(['chi_sim'])
    token = Token('PATTERN')
    assert zh._misread_llr(token, zh.raw_scores(token)) == 0.0
    zh_en = Scorer(['chi_sim', 'eng'])
    token = Token('patternz')
    assert zh_en._misread_language(token) == 'eng'
    assert zh_en._misread_llr(token, zh_en.raw_scores(token)) != 0.0
