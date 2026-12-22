# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Evaluate text plausibility on the held-out half of the corpus.

Run from the repository root:
    uv run python scripts/plausibility/evaluate.py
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
    """Score the held-out corpus and print the evaluation tables."""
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
    acc_by_kind: dict[str, list[float]] = defaultdict(list)
    n_tokens = 0
    t0 = time.perf_counter()
    for doc in docs:
        scorer = harness.scorer_for(doc.langs)
        lines = doc_lines(doc, scorer)
        page = sum(lines, start=scorer.empty())
        n_tokens += page.tokens
        r = page.rule()
        verdicts[doc.kind][r.verdict] += 1
        if doc.kind in ('text', 'ocr_text', 'half', 'numbers', 'text_wrong_lang'):
            acc_by_kind[doc.kind].append(page.accuracy().mean)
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
            # A line is genuine unless the damage altered one of its tokens
            altered = harness.changed_tokens(doc.original, doc.lines)
            genuine = [not any(flags) for flags in altered if flags]
            true_theta = sum(genuine) / len(genuine)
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

    # Word accuracy against synthetic misreads at known rates
    acc_rows: dict[float, list[tuple[float, float]]] = defaultdict(list)
    acc_err, acc_cover, misread_text = [], [], []
    acc_by_locale: dict[str, list] = defaultdict(list)
    for doc in harness.misread_docs('test', per_locale=30):
        scorer = harness.scorer_for(doc.langs)
        page = sum(doc_lines(doc, scorer), start=scorer.empty())
        truth = harness.word_accuracy(doc)
        est = page.accuracy()
        rate = harness.MISREAD_RATES[
            min(
                range(len(harness.MISREAD_RATES)),
                key=lambda i: abs(harness.MISREAD_RATES[i] - (1 - truth)),
            )
        ]
        acc_rows[rate].append((truth, est.mean))
        acc_by_locale[doc.locale].append((truth, est))
        acc_err.append(abs(est.mean - truth))
        acc_cover.append(est.low <= truth <= est.high)
        misread_text.append(page.rule().verdict is Verdict.TEXT)

    # Word accuracy against the text rendered on OCR'd pages, clean and poor
    scan_rows: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for doc in [
        *(d for d in docs if d.kind == 'ocr_text'),
        *harness.degraded_docs('test'),
        *harness.table_docs('test'),
    ]:
        if (truth := harness.ocr_word_accuracy(doc)) is None:
            continue
        scorer = harness.scorer_for(doc.langs)
        page = sum(doc_lines(doc, scorer), start=scorer.empty())
        theta, phi = page.rule().mean, page.accuracy()
        scan_rows[doc.kind].append((truth, phi.mean, theta * phi.mean))
        scan_rows[doc.kind + ' cover'].append((phi.low <= truth <= phi.high, 0, 0))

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

    print("\n== half-damaged documents: fraction of genuine lines")
    print(
        f"  mean abs error {sum(theta_err) / len(theta_err):.3f}; "
        f"90% interval covers truth {sum(theta_cover) / len(theta_cover):.0%}"
    )

    print("\n== word accuracy, synthetic misreads (every line text)")
    print(
        f"  mean abs error {sum(acc_err) / len(acc_err):.3f}; "
        f"90% interval covers truth {sum(acc_cover) / len(acc_cover):.0%}; "
        f"ruled TEXT {sum(misread_text) / len(misread_text):.0%}"
    )
    print(f"  {'nearest rate':>12} {'true':>6} {'estimate':>8}")
    for rate, pairs in sorted(acc_rows.items()):
        t = sum(p[0] for p in pairs) / len(pairs)
        e = sum(p[1] for p in pairs) / len(pairs)
        print(f"  {rate:12.2f} {t:6.3f} {e:8.3f}   n={len(pairs)}")
    print(f"  {'locale':8} {'error':>6} {'cover':>6} {'slope':>6}  (estimate vs truth)")
    for locale, rows in acc_by_locale.items():
        err = sum(abs(e.mean - t) for t, e in rows) / len(rows)
        cover = sum(e.low <= t <= e.high for t, e in rows) / len(rows)
        mt = sum(t for t, _ in rows) / len(rows)
        me = sum(e.mean for _, e in rows) / len(rows)
        var = sum((t - mt) ** 2 for t, _ in rows)
        cov = sum((t - mt) * (e.mean - me) for t, e in rows)
        print(f"  {locale:8} {err:6.3f} {cover:6.0%} {cov / var:6.2f}")
    print("\n== word accuracy against real OCR of rendered pages (word scripts)")
    print("  theta*accuracy: expected share of correct words over all lines")
    print(
        f"  {'pages':10} {'true':>6} {'accuracy':>9} {'err':>6} "
        f"{'theta*acc':>9} {'err':>6} {'cover':>6}"
    )
    for kind in sorted(k for k in scan_rows if not k.endswith('cover')):
        rows = scan_rows[kind]
        n = len(rows)
        cover = sum(c for c, _, _ in scan_rows[kind + ' cover']) / n
        print(
            f"  {kind:10} {sum(r[0] for r in rows) / n:6.3f} "
            f"{sum(r[1] for r in rows) / n:9.3f} "
            f"{sum(abs(r[1] - r[0]) for r in rows) / n:6.3f} "
            f"{sum(r[2] for r in rows) / n:9.3f} "
            f"{sum(abs(r[2] - r[0]) for r in rows) / n:6.3f} {cover:6.0%}   n={n}"
        )
    print("  estimated accuracy of other documents (truth 1 for genuine lines)")
    for kind, values in sorted(acc_by_kind.items()):
        v = sorted(values)
        print(
            f"  {kind:16} mean {sum(v) / len(v):.3f}  "
            f"10th percentile {v[len(v) // 10]:.3f}"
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
