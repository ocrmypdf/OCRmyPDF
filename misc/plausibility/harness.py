# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Score the labelled corpus, for calibration and for evaluation."""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import corpus

from ocrmypdf._plausibility._ngram import load_language
from ocrmypdf._plausibility._scorer import Scorer
from ocrmypdf._plausibility._signals import tokenize

OCR_DIR = Path('/tmp/claude-1000/s/581136842218/scratchpad/plaus/ocr')
LATIN = ('en', 'fr', 'de', 'es', 'pt_BR')


@cache
def scorer_for(langs: tuple[str, ...], calibration='default') -> Scorer:
    return Scorer(
        models=[load_language(lang) for lang in langs], calibration=calibration
    )


@dataclass
class Doc:
    """A labelled document: lines of text, or an OCR page."""

    kind: str  # 'text', a damage name, 'numbers', 'half', 'ocr_text', 'ocr_photo'
    locale: str
    langs: tuple[str, ...]  # languages the scorer is given
    lines: list[str] | None = None
    line_labels: list[int] | None = None  # 1 genuine, 0 damaged
    page: object | None = None  # OcrElement
    original: list[str] | None = None  # undamaged lines, for damaged documents

    @property
    def label(self) -> int:
        return 0 if self.kind in corpus.DAMAGES or self.kind == 'ocr_photo' else 1


def changed_tokens(original: list[str], damaged: list[str]) -> list[list[bool]]:
    """Per line, whether each token was altered by the damage."""
    out = []
    for a, b in zip(original, damaged, strict=True):
        ta, tb = [t.text for t in tokenize(a)], [t.text for t in tokenize(b)]
        if len(ta) != len(tb):
            out.append([True] * len(tb))
        else:
            out.append([x != y for x, y in zip(ta, tb, strict=True)])
    return out


def text_docs(split: str, per_locale: int, seed: int = 0) -> Iterator[Doc]:
    """Genuine, damaged, half-damaged and numeric documents."""
    rng = random.Random(f'docs{split}{seed}')
    for locale, lang in corpus.LOCALES.items():
        docs = corpus.documents(locale, split)
        rng.shuffle(docs)
        docs = docs[:per_locale]
        for i, lines in enumerate(docs):
            yield Doc('text', locale, (lang,), lines, [1] * len(lines))
            damage = list(corpus.DAMAGES)[i % len(corpus.DAMAGES)]
            damaged = corpus.DAMAGES[damage](lines, rng)
            yield Doc(
                damage, locale, (lang,), damaged, [0] * len(lines), original=lines
            )
            keep = [rng.random() < 0.5 for _ in lines]
            half = [a if k else b for a, b, k in zip(lines, damaged, keep, strict=True)]
            yield Doc(
                'half', locale, (lang,), half, [int(k) for k in keep], original=lines
            )
            if locale in LATIN[1:] and i % 2 == 0:
                # Language not given to the scorer
                yield Doc('text_wrong_lang', locale, ('eng',), lines, [1] * len(lines))
            if locale in ('ru', 'el', 'zh_CN') and i % 2 == 0:
                yield Doc('text_wrong_lang', locale, ('eng',), lines, [1] * len(lines))
    for _ in range(per_locale * 2):
        lines = corpus.numeric_document(rng)
        yield Doc('numbers', 'num', ('eng',), lines, [1] * len(lines))


MISREAD_RATES = (0.0, 0.02, 0.05, 0.1, 0.2, 0.3)


def misread_docs(split: str, per_locale: int, seed: int = 0) -> Iterator[Doc]:
    """Genuine documents with OCR misreads at known rates; every line is text.

    Kept apart from :func:`text_docs`, which calibration uses, because their
    tokens are a mix of genuine and not.
    """
    rng = random.Random(f'misread{split}{seed}')
    for locale, lang in corpus.LOCALES.items():
        docs = corpus.documents(locale, split)
        rng.shuffle(docs)
        for i, lines in enumerate(docs[:per_locale]):
            rate = MISREAD_RATES[i % len(MISREAD_RATES)]
            damaged = corpus.misread(lines, rng, rate)
            yield Doc(
                'misread', locale, (lang,), damaged, [1] * len(lines), original=lines
            )


def word_accuracy(doc: Doc) -> float:
    """The true share of unaltered tokens."""
    assert doc.original is not None and doc.lines is not None
    flags = [f for line in changed_tokens(doc.original, doc.lines) for f in line]
    return 1.0 - sum(flags) / max(1, len(flags))


def ocr_docs(split: str) -> Iterator[Doc]:
    jobs = corpus.build_ocr(OCR_DIR, split, pages_per_lang=6)
    for job, page in corpus.iter_ocr_pages(jobs):
        kind = 'ocr_text' if job.label == 'text' else 'ocr_photo'
        locale = next((k for k, v in corpus.LOCALES.items() if v == job.lang), job.lang)
        yield Doc(kind, locale, (job.lang,), page=page)
