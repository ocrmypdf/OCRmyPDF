# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Score the labelled corpus, for calibration and for evaluation."""

from __future__ import annotations

import random
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path

import corpus

from ocrmypdf._plausibility._scorer import LINE_CLASSES, Scorer, line_tokens
from ocrmypdf._plausibility._signals import Token, tokenize

OCR_DIR = Path('/tmp/claude-1000/s/581136842218/scratchpad/plaus/ocr')
LATIN = ('en', 'fr', 'de', 'es', 'pt_BR')


@cache
def scorer_for(
    langs: tuple[str, ...], calibration='default', engine: str = 'tesseract'
) -> Scorer:
    """Return a cached scorer for these languages, calibration and engine."""
    return Scorer(langs, calibration=calibration, engine=engine)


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
        """1 if the document is genuine text, 0 if it is damaged or noise."""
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


def ocr_docs(split: str, engine: str = 'tesseract') -> Iterator[Doc]:
    """Yield the OCR pages of one split as documents, OCRing them if needed."""
    jobs = corpus.build_ocr(OCR_DIR, split, pages_per_lang=6, engine=engine)
    for job, page in corpus.iter_ocr_pages(jobs):
        kind = 'ocr_text' if job.label == 'text' else 'ocr_photo'
        locale = next((k for k, v in corpus.LOCALES.items() if v == job.lang), job.lang)
        original = job.lines if job.label == 'text' else None
        yield Doc(kind, locale, (job.lang,), page=page, original=original)


DEGRADED_DIR = OCR_DIR.with_name('degraded')
SEVERITIES = (1, 2, 3)
WORD_SCRIPTS = tuple(
    lang for lang in corpus.LOCALES.values() if lang not in corpus.CJK_FONT_INDEX
)


def degraded_docs(
    split: str,
    pages_per_lang: int = 6,
    severities: tuple[int, ...] = SEVERITIES,
    engine: str = 'tesseract',
) -> Iterator[Doc]:
    """Text pages OCR'd from poor scans; the rendered text is the truth."""
    jobs = corpus.build_degraded_ocr(
        DEGRADED_DIR, split, pages_per_lang, severities, engine=engine
    )
    for job, page in corpus.iter_ocr_pages(jobs):
        locale = next(k for k, v in corpus.LOCALES.items() if v == job.lang)
        severity = job.name.rsplit('-s', 1)[1]
        yield Doc(
            f'scan_s{severity}', locale, (job.lang,), page=page, original=job.lines
        )


TABLE_DIR = OCR_DIR.with_name('tables')
TABLE_SEVERITIES = (0, 1, 2, 3)


def table_docs(
    split: str,
    pages_per_lang: int = 8,
    severities: tuple[int, ...] = TABLE_SEVERITIES,
    engine: str = 'tesseract',
) -> Iterator[Doc]:
    """Ruled tables of figures among prose, OCR'd; the drawn text is the truth."""
    jobs = corpus.build_table_ocr(
        TABLE_DIR, split, pages_per_lang, severities, engine=engine
    )
    for job, page in corpus.iter_ocr_pages(jobs):
        locale = next(k for k, v in corpus.LOCALES.items() if v == job.lang)
        severity = job.name.rsplit('-t', 1)[1]
        yield Doc(
            f'table_t{severity}', locale, (job.lang,), page=page, original=job.lines
        )


def correct_words(truth: list[str], ocr: list[str], unordered: bool) -> list[bool]:
    """Which OCR words match the true text.

    Words are aligned in order first. When ``unordered``, as for tables and
    columns that OCR may read in another order, a word left over is also
    correct if the truth has an unmatched copy of it.
    """
    matcher = SequenceMatcher(None, truth, ocr, autojunk=False)
    correct = [False] * len(ocr)
    matched_truth = [False] * len(truth)
    for block in matcher.get_matching_blocks():
        correct[block.b : block.b + block.size] = [True] * block.size
        matched_truth[block.a : block.a + block.size] = [True] * block.size
    if unordered:
        spare = Counter(w for w, m in zip(truth, matched_truth, strict=True) if not m)
        for i, word in enumerate(ocr):
            if not correct[i] and spare[word] > 0:
                spare[word] -= 1
                correct[i] = True
    return correct


def ocr_word_truth(doc: Doc) -> list[list[tuple[Token, bool]]] | None:
    """Each OCR line's words, and whether each matches the rendered text.

    OCR words are aligned to the words rendered on the page; a word counts
    as correct only if it is in an aligned run of identical words, or, in a
    table, if it matches a word no aligned run took. Pages in scripts written
    without spaces between words have no word truth.
    """
    assert doc.page is not None and doc.original is not None
    if doc.langs[0] not in WORD_SCRIPTS:
        return None

    def norm(s: str) -> str:
        return unicodedata.normalize('NFKC', s)

    # render_page draws at most 70 characters of each line
    truth = [norm(t.text) for line in doc.original for t in tokenize(line[:70])]
    lines = [
        list(tokenize(line_tokens(line)))
        for line in doc.page.iter_by_class(*LINE_CLASSES)  # type: ignore[attr-defined]
    ]
    ocr = [norm(t.text) for line in lines for t in line]
    flags = iter(correct_words(truth, ocr, unordered=doc.kind.startswith('table')))
    return [[(t, next(flags)) for t in line] for line in lines]


def ocr_word_accuracy(doc: Doc) -> float | None:
    """The true share of OCR words that match the rendered text."""
    lines = ocr_word_truth(doc)
    words = [ok for line in lines or [] for _, ok in line]
    if not words:
        return None
    return sum(words) / len(words)
