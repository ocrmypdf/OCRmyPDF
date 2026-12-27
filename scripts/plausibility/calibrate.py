# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Fit the packaged calibration from the training half of the corpus.

Run from the repository root:
    uv run python scripts/plausibility/calibrate.py

The OCR engine's confidence means something different for each engine, so
the mark and word confidence calibrations are fitted per engine, from that
engine's OCR of the same training pages:
    uv run python scripts/plausibility/calibrate.py --engine rapidocr
"""

from __future__ import annotations

import argparse
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import harness  # noqa: E402

from ocrmypdf._plausibility._calibration import (  # noqa: E402
    Calibration,
    CalibrationSet,
)
from ocrmypdf._plausibility._scorer import (  # noqa: E402
    BIN_SPECS,
    CALIBRATION_PATH,
    CONFIDENCE_CALIBRATION_PATHS,
    LINE_CLASSES,
    MISREAD_CALIBRATION_PATH,
    Scorer,
    judges_misread,
    line_tokens,
)
from ocrmypdf._plausibility._signals import script_of, tokenize  # noqa: E402

CAP = 3000  # tokens per (kind, locale), so no one source dominates
MISREAD_PER_LOCALE = 200
MISREAD_PRIOR = 50  # pseudo-examples per bin drawing a language toward the pool
MISREAD_POOL_CAP = 1500  # misread tokens per language in the pooled fit


def _print_tables(cal: Calibration) -> None:
    print("weights", {k: round(v, 3) for k, v in cal.weights.items()})
    for name, table in cal.tables.items():
        spec = table.spec
        pts = [spec.lo + i * spec.width for i in range(spec.count)]
        print(
            name,
            ' '.join(f"{x:g}:{v:+.1f}" for x, v in zip(pts, table.llr, strict=True)),
        )


def _balance(genuine: list[dict], misread: list[dict], seed: int) -> list[dict]:
    """At most four genuine words per misread one, so neither class dominates."""
    genuine = list(genuine)
    random.Random(seed).shuffle(genuine)
    return genuine[: 4 * len(misread)]


def fit_misread():
    """Genuine words against OCR misreads of them, in otherwise genuine text.

    Each language gets its own tables, since how often a genuine word is
    missing from a language's word list varies widely, shrunk toward the
    pooled tables and sharing their weights; languages without their own use
    the pooled calibration.
    """
    genuine: dict[str, list[dict]] = defaultdict(list)
    misread: dict[str, list[dict]] = defaultdict(list)
    for doc in harness.misread_docs('train', per_locale=MISREAD_PER_LOCALE):
        (lang,) = doc.langs
        scorer = harness.scorer_for(doc.langs, calibration=None)
        altered = harness.changed_tokens(doc.original, doc.lines)
        for line, flags in zip(doc.lines, altered, strict=True):
            for t, changed in zip(tokenize(line), flags, strict=True):
                (misread if changed else genuine)[lang].append(scorer.raw_scores(t))
    pooled_genuine, pooled_misread = [], []
    for lang in sorted(misread):
        g = _balance(genuine[lang], misread[lang], seed=1)
        pooled_genuine.extend(g[: 4 * MISREAD_POOL_CAP])
        pooled_misread.extend(misread[lang][:MISREAD_POOL_CAP])
    pooled = Calibration.fit(
        _balance(pooled_genuine, pooled_misread, seed=1), pooled_misread, BIN_SPECS
    )
    print(f"misread calibration, pooled: misread {len(pooled_misread)}")
    _print_tables(pooled)
    by_language = {}
    for lang in sorted(misread):
        g = _balance(genuine[lang], misread[lang], seed=1)
        n = len(misread[lang])
        print(f"misread calibration, {lang}: genuine {len(g)} misread {n}")
        by_language[lang] = cal = Calibration.fit(
            g,
            misread[lang],
            BIN_SPECS,
            fit_weights=False,
            prior=pooled,
            prior_strength=MISREAD_PRIOR,
        )
        # How much signals overlap is a property of the signals, not of the
        # language; fitted per language, weights follow the corpus too closely.
        cal.weights = dict(pooled.weights)
        _print_tables(cal)
    CalibrationSet(pooled, by_language).save(MISREAD_CALIBRATION_PATH)


MARK_SIGNALS = ('shape', 'confidence', 'geometry')


def fit_marks(engine: str = 'tesseract') -> None:
    """Fit how numbers, symbols and single letters show OCR errors.

    Their spelling says little, so the evidence is mostly the OCR engine's
    confidence, which synthetic misreads cannot supply: the truth is the
    engine's real output on rendered pages, including ruled tables of
    figures, whose rules and borders OCR reads as stray marks.
    """
    correct, wrong = [], []
    for doc in _real_ocr_train_docs(engine):
        truth = harness.ocr_word_truth(doc)
        if not truth:
            continue
        scorer = harness.scorer_for(doc.langs, calibration=None)
        for line in truth:
            for t, ok in line:
                if judges_misread(t) or any(script_of(c) == 'CJK' for c in t.text):
                    continue
                raw = scorer.raw_scores(t)
                (correct if ok else wrong).append(
                    {k: v for k, v in raw.items() if k in MARK_SIGNALS}
                )
    print(f"mark calibration, {engine}: correct {len(correct)} wrong {len(wrong)}")
    specs = {k: BIN_SPECS[k] for k in MARK_SIGNALS}
    cal = Calibration.fit(correct, wrong, specs)
    cal.save(CONFIDENCE_CALIBRATION_PATHS[engine][0])
    _print_tables(cal)


def _real_ocr_train_docs(engine: str = 'tesseract') -> list[harness.Doc]:
    return [
        *harness.table_docs('train', engine=engine),
        *harness.degraded_docs('train', engine=engine),
        *(d for d in harness.ocr_docs('train', engine) if d.kind == 'ocr_text'),
    ]


def _offset_logistic(rows: list[tuple[float, float, int]]) -> tuple[float, float]:
    """Fit P(correct) = sigmoid(offset + b * x + k) by Newton's method.

    Returns (b, k). The offset's own coefficient is held at one.
    """
    b = k = 0.0
    for _ in range(50):
        g_b = g_k = h_bb = h_bk = h_kk = 0.0
        for offset, x, y in rows:
            z = max(-30.0, min(30.0, offset + b * x + k))
            p = 1.0 / (1.0 + math.exp(-z))
            w = p * (1.0 - p)
            g_b += (y - p) * x
            g_k += y - p
            h_bb += w * x * x
            h_bk += w * x
            h_kk += w
        det = h_bb * h_kk - h_bk * h_bk
        if det <= 0:
            break
        db = (h_kk * g_b - h_bk * g_k) / det
        dk = (h_bb * g_k - h_bk * g_b) / det
        b, k = b + db, k + dk
        if abs(db) < 1e-6 and abs(dk) < 1e-6:
            break
    return b, k


def fit_word_confidence(engine: str = 'tesseract') -> None:
    """Fit how much the OCR engine's confidence in a word adds to its spelling.

    The table is the ratio of confidences of correct and wrong words in real
    OCR of rendered pages; its weight is fitted with the spelling evidence
    held fixed, so it counts only what spelling does not already show.
    """
    correct, wrong, rows = [], [], []
    for doc in _real_ocr_train_docs(engine):
        truth = harness.ocr_word_truth(doc)
        if not truth:
            continue
        scorer = harness.scorer_for(doc.langs, calibration=None)
        spelling = Scorer(
            list(doc.langs), mark_calibration=None, word_confidence_calibration=None
        )
        for line in truth:
            for t, ok in line:
                if t.confidence is None or not judges_misread(t):
                    continue
                raw = scorer.raw_scores(t)
                offset = spelling._misread_llr(t, raw)
                if offset == 0.0:
                    continue  # spelling abstains: no language writes it
                (correct if ok else wrong).append({'confidence': raw['confidence']})
                rows.append((offset, raw['confidence'], int(ok)))
    print(f"word confidence, {engine}: correct {len(correct)} wrong {len(wrong)}")
    cal = Calibration.fit(
        correct, wrong, {'confidence': BIN_SPECS['confidence']}, fit_weights=False
    )
    table = cal.tables['confidence']
    b, k = _offset_logistic([(o, table(x), y) for o, x, y in rows])
    print(f"weight over spelling {b:.3f}, intercept {k:.3f}")
    cal.weights = {'confidence': b}
    cal.save(CONFIDENCE_CALIBRATION_PATHS[engine][1])
    _print_tables(cal)


def main():
    """Fit the calibration tables and write them into the package."""
    groups: dict[tuple[int, str, str], list[dict]] = defaultdict(list)
    for doc in harness.text_docs('train', per_locale=40):
        if doc.kind == 'half':
            continue
        scorer = harness.scorer_for(doc.langs, calibration=None)
        if doc.label:
            for line in doc.lines:
                for t in tokenize(line):
                    groups[1, doc.kind, doc.locale].append(scorer.raw_scores(t))
        else:
            # Only the tokens the damage actually altered are non-text
            altered = harness.changed_tokens(doc.original, doc.lines)
            for line, flags in zip(doc.lines, altered, strict=True):
                for t, changed in zip(tokenize(line), flags, strict=True):
                    if changed:
                        groups[0, doc.kind, doc.locale].append(scorer.raw_scores(t))
    for doc in harness.ocr_docs('train'):
        scorer = harness.scorer_for(doc.langs, calibration=None)
        for line in doc.page.iter_by_class(*LINE_CLASSES):
            for t in tokenize(line_tokens(line)):
                groups[doc.label, doc.kind, doc.locale].append(scorer.raw_scores(t))

    rng = random.Random(0)
    text, garbage = [], []
    for (label, kind, locale), rows in sorted(groups.items()):
        rng.shuffle(rows)
        rows = rows[:CAP]
        (text if label else garbage).extend(rows)
        print(f"{'text' if label else 'garb'} {kind:16} {locale:6} {len(rows)}")
    print(f"text {len(text)} garbage {len(garbage)}")
    cal = Calibration.fit(text, garbage, BIN_SPECS)
    cal.save(CALIBRATION_PATH)
    _print_tables(cal)
    fit_misread()
    fit_marks()
    fit_word_confidence()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    part = parser.add_mutually_exclusive_group()
    part.add_argument('--misread', action='store_true', help="misread tables only")
    part.add_argument('--marks', action='store_true', help="mark tables only")
    part.add_argument(
        '--word-confidence', action='store_true', help="word confidence only"
    )
    parser.add_argument(
        '--engine',
        choices=sorted(CONFIDENCE_CALIBRATION_PATHS),
        default='tesseract',
        help=(
            "OCR engine whose confidence tables to fit; for engines other than "
            "Tesseract, only those (default: %(default)s)"
        ),
    )
    args = parser.parse_args()
    if args.misread and args.engine != 'tesseract':
        parser.error("the misread tables do not depend on the OCR engine")
    return args


if __name__ == '__main__':
    args = _parse_args()
    if args.misread:
        fit_misread()
    elif args.marks:
        fit_marks(args.engine)
    elif args.word_confidence:
        fit_word_confidence(args.engine)
    elif args.engine != 'tesseract':
        fit_marks(args.engine)
        fit_word_confidence(args.engine)
    else:
        main()
