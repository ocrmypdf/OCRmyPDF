# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Judge each page's OCR in the pipeline, and report on the whole document."""

from __future__ import annotations

import logging
import operator
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache, reduce
from typing import TYPE_CHECKING

from ocrmypdf._plausibility._evidence import Evidence, Verdict
from ocrmypdf._plausibility._ngram import load_language
from ocrmypdf._plausibility._scorer import Scorer

if TYPE_CHECKING:
    from ocrmypdf._pipeline import OcrEngineOutput

log = logging.getLogger(__name__)


@lru_cache(maxsize=8)
def scorer_for(languages: tuple[str, ...], engine: str | None) -> Scorer | None:
    """A scorer for the languages that have a model, or None if none do.

    Models are built from Tesseract's word lists on first use and cached, so
    building one can fail where Tesseract's tools or data are missing.
    """
    models, usable = [], []
    for lang in languages:
        try:
            models.append(load_language(lang))
        except Exception as e:  # noqa: BLE001
            log.debug("No plausibility model for language %s: %s", lang, e)
            continue
        usable.append(lang)
    if not models:
        return None
    scorer = Scorer(usable, models=models, engine=engine)
    if scorer.word_confidence_calibration is None:
        confidence = "ignored, as the OCR engine has no confidence profile"
    else:
        confidence = f"judged on the {engine} profile"
    log.debug(
        "Judging OCR plausibility in %s; word confidence %s",
        '+'.join(usable),
        confidence,
    )
    return scorer


def page_evidence(
    output: OcrEngineOutput, languages: Sequence[str], engine: str | None
) -> Evidence | None:
    """Evidence on one page's OCR, or None if it cannot be judged.

    Uses the OCR tree, or the hOCR file, for the words' confidence and
    geometry; with neither, as when the renderer made a PDF, the text alone.
    """
    scorer = scorer_for(tuple(languages), engine)
    if scorer is None:
        return None
    try:
        tree = output.ocr_tree
        if tree is None and output.ocr is not None and output.ocr.suffix == '.hocr':
            from ocrmypdf.hocrtransform import HocrParser

            tree = HocrParser(output.ocr).parse()
        if tree is not None:
            evidence = scorer.empty()
            for _line, line_evidence in scorer.ocr_lines(tree):
                evidence += line_evidence
            return evidence
        return scorer.evidence(output.text.read_text(encoding='utf-8'))
    except Exception as e:  # noqa: BLE001
        log.debug("Could not judge the plausibility of this page's OCR: %s", e)
        return None


def report(pages: Mapping[int, Evidence]) -> None:
    """Log the estimated accuracy of the document's OCR.

    Args:
        pages: Evidence on each page that was OCRed, by 0-based page number.
    """
    pages = {n: ev for n, ev in pages.items() if ev.tokens}
    if not pages:
        return
    document = reduce(operator.add, pages.values())
    for pageno, ev in sorted(pages.items()):
        log.debug(
            "Page %d OCR plausibility: text lines %s; word accuracy %s",
            pageno + 1,
            ev.rule(),
            ev.accuracy(),
        )
    overall = document.overall_accuracy()
    log.debug(
        "Estimated OCR accuracy: mean %.1f%%, 90%% credible interval %.0f%% to "
        "%.0f%%, over %d %s",
        100 * overall.mean,
        100 * overall.low,
        100 * overall.high,
        len(pages),
        'page' if len(pages) == 1 else 'pages',
    )
    low, high = round(100 * overall.low), round(100 * overall.high)
    if low == high:
        log.info("Estimated OCR accuracy: %d%% of words correct", low)
    else:
        log.info("Estimated OCR accuracy: %d-%d%% of words correct", low, high)
    not_text = [n + 1 for n, ev in pages.items() if _is_not_text(ev)]
    if not_text:
        log.info(
            "OCR found little plausible text on %s %s",
            'page' if len(not_text) == 1 else 'pages',
            page_ranges(not_text),
        )


def page_ranges(pages: Iterable[int]) -> str:
    """Page numbers, with runs of consecutive pages collapsed to ranges.

    >>> page_ranges([281, 282, 283, 284, 301])
    '281-284, 301'
    """
    runs: list[list[int]] = []
    for page in sorted(set(pages)):
        if runs and page == runs[-1][1] + 1:
            runs[-1][1] = page
        else:
            runs.append([page, page])
    return ', '.join(str(a) if a == b else f'{a}-{b}' for a, b in runs)


def _is_not_text(evidence: Evidence) -> bool:
    return evidence.rule().verdict is Verdict.NOT_TEXT
