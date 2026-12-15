# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Evaluate text plausibility on the held-out half of the corpus.

Run from the repository root:
    uv run python misc/plausibility/evaluate.py
"""

from __future__ import annotations

import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import harness  # noqa: E402

from ocrmypdf._plausibility import Verdict  # noqa: E402
from ocrmypdf._plausibility._scorer import LINE_CLASSES, line_tokens  # noqa: E402
from ocrmypdf._plausibility._signals import tokenize  # noqa: E402

V = [Verdict.TEXT, Verdict.MIXED, Verdict.UNCERTAIN, Verdict.NOT_TEXT]


def auc(pos: list[float], neg: list[float]) -> float:
    """Probability a random positive outranks a random negative."""
    ranked = sorted([(x, 1) for x in pos] + [(x, 0) for x in neg])
    rank_sum = 0.0
    i = 0
    while i < len(ranked):
        j = i
        while j < len(ranked) and ranked[j][0] == ranked[i][0]:
            j += 1
        avg = (i + j + 1) / 2
        rank_sum += avg * sum(1 for k in range(i, j) if ranked[k][1])
        i = j
    n_pos, n_neg = len(pos), len(neg)
    return (rank_sum - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg)


def doc_lines(doc, scorer):
    """Per-line evidence for a document."""
    if doc.page is not None:
        return [
            scorer.evidence(line_tokens(line))
            for line in doc.page.iter_by_class(*LINE_CLASSES)
        ]
    return [scorer.evidence(line) for line in doc.lines]


def main():
    docs = list(harness.text_docs('test', per_locale=30)) + list(
        harness.ocr_docs('test')
    )
    token_scores: dict[str, dict[int, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    verdicts: dict[str, Counter] = defaultdict(Counter)
    by_locale: dict[tuple[str, str], Counter] = defaultdict(Counter)
    line_stats = Counter()
    damage_flags: dict[tuple[str, float], list[bool]] = defaultdict(list)
    theta_err, theta_cover = [], []
    n_tokens = 0
    t0 = time.perf_counter()
    for doc in docs:
        scorer = harness.scorer_for(doc.langs)
        lines = doc_lines(doc, scorer)
        page = sum(lines, start=scorer.empty())
        n_tokens += page.tokens
        r = page.rule()
        verdicts[doc.kind][r.verdict] += 1
        by_locale[doc.kind, doc.locale][r.verdict] += 1

        if doc.kind in ('text', 'ocr_text', 'ocr_photo') or doc.label == 0:
            # Token-level separation, per signal and combined
            toks = (
                [
                    t
                    for line in doc.page.iter_by_class(*LINE_CLASSES)
                    for t in tokenize(line_tokens(line))
                ]
                if doc.page is not None
                else [t for line in doc.lines for t in tokenize(line)]
            )
            for t in toks[:400]:
                llrs = scorer.token_llrs(t)
                for s, v in llrs.items():
                    token_scores[s][doc.label].append(v)
                token_scores['combined'][doc.label].append(
                    sum(scorer.weights.get(s, 1) * v for s, v in llrs.items())
                )

        for thr in (0.8, 0.9):
            flagged = page.rule(threshold=thr).verdict is not Verdict.TEXT
            damage_flags[doc.kind, thr].append(flagged)

        if doc.kind == 'half':
            altered = harness.changed_tokens(doc.original, doc.lines)
            n_true = n_all = 0
            for flags, label in zip(altered, doc.line_labels, strict=True):
                n_all += len(flags)
                n_true += len(flags) if label else flags.count(False)
            true_theta = n_true / n_all
            theta_err.append(abs(r.mean - true_theta))
            theta_cover.append(r.low <= true_theta <= r.high)
            for ev, label in zip(lines, doc.line_labels, strict=True):
                for mode, rr in (
                    ('alone', ev.classify()),
                    ('context', ev.classify(context=page)),
                ):
                    if rr.verdict is Verdict.TEXT:
                        line_stats[mode, 'right' if label else 'wrong'] += 1
                    elif rr.verdict is Verdict.NOT_TEXT:
                        line_stats[mode, 'wrong' if label else 'right'] += 1
                    else:
                        line_stats[mode, 'undecided'] += 1
        if doc.kind in ('ocr_text', 'text', 'ocr_photo'):
            for ev in lines:
                if ev.classify(context=page).verdict is Verdict.NOT_TEXT:
                    line_stats[doc.kind, 'genuine line ruled not_text'] += 1
                line_stats[doc.kind, 'lines'] += 1
    elapsed = time.perf_counter() - t0

    print("== token AUC (genuine vs non-text), held-out")
    for s, d in sorted(token_scores.items()):
        if d[1] and d[0]:
            print(f"  {s:11} {auc(d[1], d[0]):.3f}   n={len(d[1])}/{len(d[0])}")

    print("\n== document verdicts")
    print(f"  {'kind':16}" + ''.join(f"{v.value:>10}" for v in V))
    for kind, c in sorted(verdicts.items()):
        n = sum(c.values())
        print(f"  {kind:16}" + ''.join(f"{c[v] / n:10.0%}" for v in V) + f"   n={n}")

    print("\n== genuine documents not ruled TEXT, by locale")
    for (kind, locale), c in sorted(by_locale.items()):
        if kind in ('text', 'text_wrong_lang', 'numbers', 'ocr_text'):
            n = sum(c.values())
            if c[Verdict.TEXT] < n:
                print(
                    f"  {kind:16} {locale:6} "
                    + ' '.join(f"{v.value}={c[v]}" for v in V if c[v])
                    + f" / {n}"
                )

    print("\n== flagged as damaged: page.rule(threshold=t) is not TEXT")
    print(f"  {'kind':16} {'t=0.8':>6} {'t=0.9':>6}")
    for kind in sorted({k for k, _ in damage_flags}):
        rates = [damage_flags[kind, t] for t in (0.8, 0.9)]
        cells = ' '.join(f"{sum(f) / len(f):6.0%}" for f in rates)
        print(f"  {kind:16} {cells}   n={len(rates[0])}")

    print("\n== half-damaged documents: fraction of genuine tokens")
    print(
        f"  mean abs error {sum(theta_err) / len(theta_err):.3f}; "
        f"90% interval covers truth {sum(theta_cover) / len(theta_cover):.0%}"
    )

    print("\n== lines of half-damaged documents")
    for mode in ('alone', 'context'):
        right, wrong, und = (
            line_stats[mode, k] for k in ('right', 'wrong', 'undecided')
        )
        n = right + wrong + und
        print(
            f"  {mode:8} decided {1 - und / n:.0%}, of which correct "
            f"{right / max(1, right + wrong):.1%}"
        )
    for kind in ('text', 'ocr_text', 'ocr_photo'):
        n = line_stats[kind, 'lines']
        bad = line_stats[kind, 'genuine line ruled not_text']
        print(f"  {kind} lines NOT_TEXT in context: {bad}/{n} ({bad / n:.1%})")

    print(
        f"\n{n_tokens} tokens in {elapsed:.1f}s "
        f"({n_tokens / elapsed:,.0f} tokens/s, including rulings)"
    )


if __name__ == '__main__':
    main()
