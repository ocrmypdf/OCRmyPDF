# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""End-to-end tests of text plausibility scoring with real language data."""

from __future__ import annotations

import random
import textwrap
from functools import cache

import pytest

from ocrmypdf._exec import tesseract
from ocrmypdf._plausibility import Verdict
from ocrmypdf._plausibility._calibration import (
    BinSpec,
    Calibration,
    CalibrationSet,
    Table,
)
from ocrmypdf._plausibility._scorer import (
    CONFIDENCE_CALIBRATION_PATHS,
    Scorer,
)
from ocrmypdf._plausibility._signals import Token
from ocrmypdf.hocrtransform import HocrParser

from .conftest import needs_word_lists

pytestmark = needs_word_lists


@cache
def _installed_languages() -> frozenset[str]:
    try:
        return frozenset(tesseract.get_languages())
    except Exception:  # noqa: BLE001
        return frozenset()


def needs_languages(*langs: str):
    """Skip unless these Tesseract languages are installed.

    Building each language's model takes seconds, and CI installs few
    languages, so tests that need more than English are also slow.
    """

    def mark(func):
        missing = sorted(set(langs) - _installed_languages())
        func = pytest.mark.slow(func)
        return pytest.mark.skipif(
            bool(missing), reason=f"needs Tesseract languages {', '.join(missing)}"
        )(func)

    return mark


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


@needs_languages('deu')
def test_misread_calibration_follows_the_language():
    """Each language's own misread calibration judges its words."""
    ignore = dict.fromkeys(['hygiene', 'shape', 'ngram', 'lexicon'], 0.0)
    lenient = Calibration({}, ignore)  # every signal counts for nothing
    strict = Calibration(
        {'lexicon': Table(BinSpec(-10.0, 10.0, 1.0), [-5.0] * 10 + [0.0] * 11)},
        ignore | {'lexicon': 1.0},
    )
    word = Token('qwertyzzz')  # unknown in English and German
    eng = Scorer(['eng'], misread_calibration=CalibrationSet(lenient, {'eng': strict}))
    deu = Scorer(['deu'], misread_calibration=CalibrationSet(lenient, {'eng': strict}))
    assert eng._misread_llr(word, eng.raw_scores(word)) == -5.0
    assert deu._misread_llr(word, deu.raw_scores(word)) == 0.0


@needs_languages('rus')
def test_misread_calibration_with_several_languages_uses_best_match():
    """A word is judged by the calibration of the language it best fits."""
    pooled = Calibration({}, {})
    cals = CalibrationSet(pooled, {'eng': pooled, 'rus': pooled})
    scorer = Scorer(['eng', 'rus'], misread_calibration=cals)
    assert scorer._misread_language(Token('приветствие')) == 'rus'
    assert scorer._misread_language(Token('greetings')) == 'eng'


@needs_languages('rus')
def test_misread_needs_a_language_that_writes_the_word():
    """A word in a script no loaded language uses says nothing about misreads."""
    rus = Scorer(['rus'])
    for word in ('PATTERN', 'qwertyzzz'):
        token = Token(word)
        assert rus._misread_llr(token, rus.raw_scores(token)) == 0.0
    token = Token('ПРИВЕТСТВИЕ')
    assert rus._misread_llr(token, rus.raw_scores(token)) != 0.0


@needs_languages('chi_sim')
def test_no_misread_judgement_for_languages_without_word_evidence():
    """Latin words in a Chinese document are not judged by the Chinese model."""
    zh = Scorer(['chi_sim'])
    token = Token('PATTERN')
    assert zh._misread_llr(token, zh.raw_scores(token)) == 0.0
    zh_en = Scorer(['chi_sim', 'eng'])
    token = Token('patternz')
    assert zh_en._misread_language(token) == 'eng'
    assert zh_en._misread_llr(token, zh_en.raw_scores(token)) != 0.0


def _confidence_only(llr_low: float, llr_high: float) -> Calibration:
    """Confidence under 0.5 counts llr_low, from 0.5 llr_high; nothing else."""
    spec = BinSpec(0.0, 1.0, 0.5)
    return Calibration(
        {'confidence': Table(spec, [llr_low, llr_high, llr_high])},
        {'confidence': 1.0, 'shape': 0.0, 'hygiene': 0.0},
    )


def test_numbers_and_marks_judged_by_the_mark_calibration():
    """Numbers and marks are judged by the OCR engine's confidence.

    Their spelling is too short or too numeric to show a misread.
    """
    marks = _confidence_only(-3.0, 2.0)
    scorer = Scorer(['eng'], mark_calibration=marks)
    for text in ('|', '$2,9275', 'i', '1,234.56'):
        doubtful = Token(text, confidence=0.1)
        assert scorer._misread_llr(doubtful, {'confidence': 0.1}) == -3.0
        sure = Token(text, confidence=0.95)
        assert scorer._misread_llr(sure, {'confidence': 0.95}) == 2.0


def test_mark_calibration_leaves_words_and_cjk_alone():
    marks = _confidence_only(-3.0, 2.0)
    scorer = Scorer(['eng'], mark_calibration=marks)
    word = Token('committee', confidence=0.1)
    assert scorer._misread_llr(word, scorer.raw_scores(word)) != -3.0
    cjk = Token('中文', confidence=0.1)
    assert scorer._misread_llr(cjk, scorer.raw_scores(cjk)) == 0.0


def test_without_mark_calibration_numbers_and_marks_say_nothing():
    scorer = Scorer(['eng'], mark_calibration=None)
    token = Token('|', confidence=0.1)
    assert scorer._misread_llr(token, scorer.raw_scores(token)) == 0.0


def test_doubtful_stray_marks_lower_word_accuracy(scorer):
    """Low-confidence marks read from rules and borders are OCR errors."""
    words = [Token(w, confidence=0.95) for w in ENGLISH.split()]
    clean = scorer.empty()
    marked = scorer.empty()
    for i in range(0, len(words), 8):
        line = words[i : i + 8]
        clean = clean + scorer.evidence(line)
        marks = [Token('|', confidence=0.3), Token(':', confidence=0.25)]
        marked = marked + scorer.evidence([marks[0], *line, marks[1]])
    assert clean.accuracy().mean - marked.accuracy().mean > 0.05


def test_confident_figures_do_not_lower_word_accuracy(scorer):
    figures = ['12,500.00', '15.03.2024', '$4,228.08', '35.3%', '431']
    words = [Token(w, confidence=0.95) for w in ENGLISH.split()]
    plain = scorer.empty()
    tabled = scorer.empty()
    for i in range(0, len(words), 8):
        line = words[i : i + 8]
        plain = plain + scorer.evidence(line)
        nums = [Token(f, confidence=0.95) for f in figures]
        tabled = tabled + scorer.evidence([*line, *nums])
    assert tabled.accuracy().mean > plain.accuracy().mean - 0.02


def test_word_confidence_adds_to_spelling():
    """The OCR engine's confidence in a word adds to what its spelling shows."""
    word_conf = _confidence_only(-2.0, 1.0)
    scorer = Scorer(['eng'], word_confidence_calibration=word_conf)
    plain = Scorer(['eng'], word_confidence_calibration=None)
    for text in ('committee', 'cece'):
        for conf, delta in ((0.1, -2.0), (0.95, 1.0)):
            token = Token(text, confidence=conf)
            raw = scorer.raw_scores(token)
            spelling = plain._misread_llr(token, raw)
            assert scorer._misread_llr(token, raw) == pytest.approx(spelling + delta)
    token = Token('committee')
    raw = scorer.raw_scores(token)
    assert scorer._misread_llr(token, raw) == plain._misread_llr(token, raw)


def test_spelling_ignores_signals_the_misread_calibration_lacks():
    """Confidence and box size count only through their own calibrations."""
    scorer = Scorer(['eng'], word_confidence_calibration=None)
    bare = Token('committee')
    measured = Token('committee', confidence=0.1, width=200, line_height=30)
    assert scorer._misread_llr(measured, scorer.raw_scores(measured)) == (
        scorer._misread_llr(bare, scorer.raw_scores(bare))
    )


def test_numbers_and_marks_without_confidence_say_nothing():
    """Without OCR confidence, shape alone is not judged.

    Its tables were learned from OCR noise, not from clean text layers.
    """
    scorer = Scorer(['eng'])
    for text in ('|', '431', '$4,228.08', 'a'):
        token = Token(text)
        assert scorer._misread_llr(token, scorer.raw_scores(token)) == 0.0


def _tables(cal: Calibration | None) -> dict | None:
    return cal.to_dict() if cal is not None else None


@pytest.mark.parametrize('engine', ['tesseract', 'rapidocr'])
def test_confidence_calibrations_follow_the_engine(engine):
    """Each OCR engine's confidence means something different."""
    marks_path, words_path = CONFIDENCE_CALIBRATION_PATHS[engine]
    scorer = Scorer(['eng'], engine=engine)
    assert _tables(scorer.mark_calibration) == Calibration.load(marks_path).to_dict()
    assert (
        _tables(scorer.word_confidence_calibration)
        == Calibration.load(words_path).to_dict()
    )


def test_tesseract_is_the_default_engine():
    default, tesseract = Scorer(['eng']), Scorer(['eng'], engine='tesseract')
    assert _tables(default.mark_calibration) == _tables(tesseract.mark_calibration)
    assert _tables(default.word_confidence_calibration) == _tables(
        tesseract.word_confidence_calibration
    )


def test_rapidocr_confidence_is_not_read_as_tesseract_confidence():
    tesseract, rapidocr = Scorer(['eng']), Scorer(['eng'], engine='rapidocr')
    assert _tables(rapidocr.mark_calibration) != _tables(tesseract.mark_calibration)
    assert _tables(rapidocr.word_confidence_calibration) != _tables(
        tesseract.word_confidence_calibration
    )


def test_unknown_engine_confidence_is_ignored():
    """Without a calibration for the engine, its confidence says nothing.

    Numbers and marks are then unjudged, and words judged by spelling alone.
    """
    scorer = Scorer(['eng'], engine='some-other-ocr')
    assert scorer.mark_calibration is None
    assert scorer.word_confidence_calibration is None
    spelling = Scorer(['eng'], word_confidence_calibration=None)
    for text in ('|', '431', 'committee', 'cece'):
        for conf in (0.1, 0.95):
            token = Token(text, confidence=conf)
            raw = scorer.raw_scores(token)
            if text in ('|', '431'):
                assert scorer._misread_llr(token, raw) == 0.0
            else:
                assert scorer._misread_llr(token, raw) == spelling._misread_llr(
                    token, raw
                )


def test_explicit_confidence_calibrations_override_the_engine():
    marks = _confidence_only(-3.0, 2.0)
    word_conf = _confidence_only(-2.0, 1.0)
    scorer = Scorer(
        ['eng'],
        engine='some-other-ocr',
        mark_calibration=marks,
        word_confidence_calibration=word_conf,
    )
    assert scorer.mark_calibration is marks
    assert scorer.word_confidence_calibration is word_conf
    scorer = Scorer(['eng'], engine='rapidocr', mark_calibration=None)
    assert scorer.mark_calibration is None
    assert scorer.word_confidence_calibration is not None
