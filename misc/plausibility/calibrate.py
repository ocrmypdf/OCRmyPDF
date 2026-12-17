# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Fit the packaged calibration from the training half of the corpus.

Run from the repository root:
    uv run python misc/plausibility/calibrate.py
"""

from __future__ import annotations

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
    LINE_CLASSES,
    MISREAD_CALIBRATION_PATH,
    line_tokens,
)
from ocrmypdf._plausibility._signals import tokenize  # noqa: E402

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


def main():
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


if __name__ == '__main__':
    if sys.argv[1:] == ['--misread']:
        fit_misread()
    else:
        main()
