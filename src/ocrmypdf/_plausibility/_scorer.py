# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Turn text, or OCR output, into evidence about its plausibility."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from ocrmypdf._plausibility._calibration import BinSpec, Calibration, CalibrationSet
from ocrmypdf._plausibility._evidence import Evidence
from ocrmypdf._plausibility._ngram import Lexicon, NgramModel, load_language
from ocrmypdf._plausibility._signals import (
    Token,
    _strip_wrapping,
    confidence,
    geometry,
    hygiene,
    script_of,
    shape,
    tokenize,
)
from ocrmypdf.models.ocr_element import OcrElement

LINE_CLASSES = (
    'ocr_line',
    'ocr_header',
    'ocr_footer',
    'ocr_caption',
    'ocr_textfloat',
)

BIN_SPECS: dict[str, BinSpec] = {
    'hygiene': BinSpec(-8.0, 0.5, 0.5, monotone=True),
    'shape': BinSpec(-6.0, 2.0, 0.5),
    'ngram': BinSpec(-15.0, 15.0, 1.0, monotone=True),
    'lexicon': BinSpec(-10.0, 10.0, 1.0),
    'confidence': BinSpec(-4.5, 1.5, 0.25, monotone=True),
    'geometry': BinSpec(-1.5, 0.5, 0.25),
}

CALIBRATION_PATH = Path(__file__).with_name('calibration.json')
MISREAD_CALIBRATION_PATH = Path(__file__).with_name('calibration_misread.json')
MARK_CALIBRATION_PATH = Path(__file__).with_name('calibration_marks.json')
WORD_CONFIDENCE_CALIBRATION_PATH = Path(__file__).with_name(
    'calibration_word_confidence.json'
)
RAPIDOCR_MARK_CALIBRATION_PATH = Path(__file__).with_name(
    'calibration_marks_rapidocr.json'
)
RAPIDOCR_WORD_CONFIDENCE_CALIBRATION_PATH = Path(__file__).with_name(
    'calibration_word_confidence_rapidocr.json'
)

# Each OCR engine's confidence means something different, so the mark and
# word confidence calibrations are fitted per engine: (marks, words).
CONFIDENCE_CALIBRATION_PATHS: dict[str, tuple[Path, Path]] = {
    'tesseract': (MARK_CALIBRATION_PATH, WORD_CONFIDENCE_CALIBRATION_PATH),
    'rapidocr': (
        RAPIDOCR_MARK_CALIBRATION_PATH,
        RAPIDOCR_WORD_CONFIDENCE_CALIBRATION_PATH,
    ),
}

# Languages whose words, as OCR splits them, have shown no evidence of word
# accuracy: Tesseract adds and drops spaces between CJK words, and these word
# lists hold many Latin words, so a Latin word would be judged by a model
# that knows little of it.
NO_MISREAD_EVIDENCE = frozenset(
    f'{lang}{suffix}'
    for lang in ('chi_sim', 'chi_tra', 'jpn', 'kor')
    for suffix in ('', '_vert')
)

DEFAULT_WEIGHTS: dict[str, float] = {
    'hygiene': 1.0,
    'shape': 1.0,
    'ngram': 0.5,
    'lexicon': 1.0,
    'confidence': 1.0,
    'geometry': 1.0,
}


def _has_digit(text: str) -> bool:
    return any(c.isdigit() for c in text)


class Scorer:
    """Scores tokens against a set of languages and gathers the evidence.

    Args:
        languages: Tesseract language codes whose word lists to model; with
            ``models``, the languages those models are for, if known.
        models: Instead of loading ``languages``, ready-made (model, lexicon)
            pairs.
        weights: How much each signal counts when signals are combined;
            by default the calibration's weights.
        calibration: Maps raw signal scores to log-likelihood ratios. By
            default the packaged calibration, if there is one; None uses the
            raw scores as they are.
        misread_calibration: Maps raw signal scores to log-likelihood ratios
            of a genuine word against a misread one, for estimating word
            accuracy, per language or pooled. By default the packaged one, if
            there is one; None takes misreads for garbage.
        mark_calibration: Maps raw signal scores of numbers, symbols and
            single letters, whose spelling says little, to log-likelihood
            ratios of a correct reading against an OCR error, from the OCR
            engine's confidence and their shape; tokens without a
            confidence are not judged. By default the packaged one fitted
            to ``engine``, if there is one; None leaves them unjudged.
        word_confidence_calibration: Maps the OCR engine's confidence in a
            word to a log-likelihood ratio of a correct reading, added to
            what the word's spelling shows. By default the packaged one
            fitted to ``engine``, if there is one; None ignores confidence.
        engine: The OCR engine whose confidences the tokens carry, which
            chooses the default mark and word confidence calibrations. An
            engine with none packaged has its confidence ignored.
    """

    def __init__(
        self,
        languages: Sequence[str] | None = None,
        *,
        models: Sequence[tuple[NgramModel, Lexicon]] | None = None,
        weights: Mapping[str, float] | None = None,
        calibration: Calibration | None | str = 'default',
        misread_calibration: CalibrationSet | Calibration | None | str = 'default',
        mark_calibration: Calibration | None | str = 'default',
        word_confidence_calibration: Calibration | None | str = 'default',
        engine: str | None = 'tesseract',
    ):
        if models is None:
            languages = list(languages or ('eng',))
            models = [load_language(lang) for lang in languages]
        self.models = list(models)
        self.languages: list[str | None] = (
            list(languages) if languages else [None] * len(self.models)
        )
        if len(self.languages) != len(self.models):
            raise ValueError("need one language per model")
        if calibration == 'default':
            calibration = (
                Calibration.load(CALIBRATION_PATH)
                if CALIBRATION_PATH.exists()
                else None
            )
        assert not isinstance(calibration, str)
        self.calibration = calibration
        if misread_calibration == 'default':
            misread_calibration = (
                CalibrationSet.load(MISREAD_CALIBRATION_PATH)
                if MISREAD_CALIBRATION_PATH.exists() and calibration is not None
                else None
            )
        elif isinstance(misread_calibration, Calibration):
            misread_calibration = CalibrationSet(misread_calibration)
        assert not isinstance(misread_calibration, str | Calibration)
        self.misread_calibration = misread_calibration
        self.engine = engine
        paths = CONFIDENCE_CALIBRATION_PATHS.get(engine) if engine else None
        mark_path, word_path = paths or (None, None)
        if mark_calibration == 'default':
            mark_calibration = _load_if_judging(mark_path, misread_calibration)
        assert not isinstance(mark_calibration, str)
        self.mark_calibration = mark_calibration
        if word_confidence_calibration == 'default':
            word_confidence_calibration = _load_if_judging(
                word_path, misread_calibration
            )
        assert not isinstance(word_confidence_calibration, str)
        self.word_confidence_calibration = word_confidence_calibration
        if weights is None:
            weights = calibration.weights if calibration else DEFAULT_WEIGHTS
        self.weights = dict(weights)

    def empty(self) -> Evidence:
        """An accumulator with this scorer's weights and no evidence."""
        return Evidence(self.weights)

    def _ngram(self, token: Token) -> float | None:
        if _has_digit(token.text):
            return None  # a number, code or unit: shape judges it, not words
        scores = [s for m, _ in self.models if (s := m.llr(token.text)) is not None]
        return max(scores) if scores else None

    def _lexicon(self, token: Token) -> float | None:
        if _has_digit(token.text):
            return None
        core = _strip_wrapping(token.text) or token.text
        letters = sum(1 for c in core if c.isalpha())
        if letters < 2 or 'CJK' in {script_of(c) for c in core}:
            return None
        # The score is the word length, signed by whether the word is known:
        # short strings are often in a large word list by chance, long ones
        # rarely. Only calibration turns it into a likelihood ratio.
        if any(core in lex for _, lex in self.models):
            return min(10, letters)
        if any(m.coverage(core) >= 0.9 for m, _ in self.models):
            return -min(10, letters)  # known script, unknown word
        return None

    def token_llrs(self, token: Token) -> dict[str, float]:
        """Each signal's log-likelihood ratio for one token."""
        raw = self.raw_scores(token)
        return self.calibration.apply(raw) if self.calibration else raw

    def _misread_llr(self, token: Token, raw: Mapping[str, float]) -> float:
        """Combined log-likelihood ratio of a genuine word against a misread.

        Words are judged by their spelling, but a word in a script no loaded
        language uses says nothing either way. Nor does a run of CJK, where
        one misread character among many barely changes how plausible the
        run looks. Numbers, symbols and single letters are judged by the
        mark calibration, if there is one.
        """
        assert self.misread_calibration is not None
        if not judges_misread(token):
            return self._mark_llr(token, raw)
        core = _strip_wrapping(token.text) or token.text
        if not any(m.coverage(core) >= 0.9 for m, _ in self.models):
            return 0.0  # no loaded language writes it; a misread is a guess
        lang = self._misread_language(token)
        if lang in NO_MISREAD_EVIDENCE:
            return 0.0
        cal = self.misread_calibration.for_language(lang)
        return _tabled_llr(cal, raw) + _tabled_llr(
            self.word_confidence_calibration, raw
        )

    def _misread_language(self, token: Token) -> str | None:
        """The language a word most plausibly belongs to.

        A word in a language's lexicon belongs to it; otherwise the language
        whose letter model finds it most likely. Languages with no evidence
        of misreads are passed over when others are loaded.
        """
        candidates = [
            (lang, model, lex)
            for lang, (model, lex) in zip(self.languages, self.models, strict=True)
            if lang not in NO_MISREAD_EVIDENCE
        ]
        if not candidates:
            return self.languages[0]
        if len(candidates) == 1:
            return candidates[0][0]
        core = _strip_wrapping(token.text) or token.text
        best, best_llr = None, -math.inf
        for lang, model, lex in candidates:
            if core in lex:
                return lang
            llr = model.llr(token.text)
            if llr is not None and llr > best_llr:
                best, best_llr = lang, llr
        return best

    def _mark_llr(self, token: Token, raw: Mapping[str, float]) -> float:
        """Log-likelihood ratio of a correct reading of a number or symbol.

        Judged only with the OCR engine's confidence: the calibration was
        learned from OCR noise, and shape alone misjudges clean text.
        """
        if token.confidence is None or any(script_of(c) == 'CJK' for c in token.text):
            return 0.0
        return _tabled_llr(self.mark_calibration, raw)

    def raw_scores(self, token: Token) -> dict[str, float]:
        """Each signal's uncalibrated score for one token."""
        llrs = {'hygiene': hygiene(token), 'shape': shape(token)}
        for name, fn in (
            ('ngram', self._ngram),
            ('lexicon', self._lexicon),
            ('confidence', confidence),
            ('geometry', geometry),
        ):
            value = fn(token)
            if value is not None:
                llrs[name] = value
        return llrs

    def evidence(self, source: str | Iterable[Token]) -> Evidence:
        """Evidence from text, or from the measured tokens of one line.

        Each line of text is one line of evidence.
        """
        ev = self.empty()
        rows = source.splitlines() if isinstance(source, str) else [source]
        for row in rows:
            tokens = list(tokenize(row))
            raws = [self.raw_scores(token) for token in tokens]
            llrs = [self.calibration.apply(r) if self.calibration else r for r in raws]
            misread = (
                [self._misread_llr(t, r) for t, r in zip(tokens, raws, strict=True)]
                if self.misread_calibration
                else None
            )
            ev.add_line(llrs, misread=misread)
        return ev

    def lines(self, text: str) -> list[Evidence]:
        """Evidence for each line of text."""
        return [self.evidence(line) for line in text.splitlines() if line.strip()]

    def ocr_lines(self, page: OcrElement) -> list[tuple[OcrElement, Evidence]]:
        """Evidence for each line of an OCR page tree."""
        return [
            (line, self.evidence(line_tokens(line)))
            for line in page.iter_by_class(*LINE_CLASSES)
        ]


def _load_if_judging(
    path: Path | None, misread_calibration: CalibrationSet | None
) -> Calibration | None:
    """A packaged calibration, if it exists and misreads are judged at all."""
    if path is None or not path.exists() or misread_calibration is None:
        return None
    return Calibration.load(path)


def _tabled_llr(cal: Calibration | None, raw: Mapping[str, float]) -> float:
    """Weighted sum of the calibrated signals that ``cal`` has tables for."""
    if cal is None:
        return 0.0
    return sum(
        cal.weights.get(s, 1.0) * cal.tables[s](v)
        for s, v in raw.items()
        if s in cal.tables
    )


def judges_misread(token: Token) -> bool:
    """Whether a token is a word whose spelling can show a misread."""
    if sum(1 for c in token.text if c.isalpha()) < 2:
        return False
    return not any(script_of(c) == 'CJK' for c in token.text)


def line_tokens(line: OcrElement) -> list[Token]:
    """The words of an OCR line, with their measurements, as tokens."""
    line_height = line.x_size or (line.bbox.height if line.bbox else None)
    return [
        Token(
            word.text,
            confidence=word.confidence,
            width=word.bbox.width if word.bbox else None,
            height=word.bbox.height if word.bbox else None,
            line_height=line_height,
        )
        for word in line.iter_by_class('ocrx_word')
    ]
