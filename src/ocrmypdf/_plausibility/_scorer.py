# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Turn text, or OCR output, into evidence about its plausibility."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from ocrmypdf._plausibility._calibration import BinSpec, Calibration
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
        languages: Tesseract language codes whose word lists to model.
        models: Instead of ``languages``, ready-made (model, lexicon) pairs.
        weights: How much each signal counts when signals are combined;
            by default the calibration's weights.
        calibration: Maps raw signal scores to log-likelihood ratios. By
            default the packaged calibration, if there is one; None uses the
            raw scores as they are.
    """

    def __init__(
        self,
        languages: Sequence[str] = ('eng',),
        *,
        models: Sequence[tuple[NgramModel, Lexicon]] | None = None,
        weights: Mapping[str, float] | None = None,
        calibration: Calibration | None | str = 'default',
    ):
        if models is None:
            models = [load_language(lang) for lang in languages]
        self.models = list(models)
        if calibration == 'default':
            calibration = (
                Calibration.load(CALIBRATION_PATH)
                if CALIBRATION_PATH.exists()
                else None
            )
        assert not isinstance(calibration, str)
        self.calibration = calibration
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
            ev.add_line([self.token_llrs(token) for token in tokenize(row)])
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
