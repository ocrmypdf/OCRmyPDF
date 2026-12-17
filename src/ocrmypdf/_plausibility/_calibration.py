# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Calibrate signal scores into log-likelihood ratios from labelled examples.

A signal's raw score is a ranking, not a probability. Calibration bins the
scores of known text and known non-text tokens and takes the log ratio of the
two histograms in each bin, which is the likelihood ratio the evidence
accumulator needs. Additive smoothing keeps sparse bins near zero, and
signals expected to be monotone are made so.

Signals overlap: a word in the lexicon also has a likely letter sequence.
Adding their ratios would count that evidence twice, so a logistic regression
over the calibrated ratios sets a weight per signal.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

_SMOOTH = 2.0  # pseudo-observations added to every bin of both classes
_LLR_LIMIT = 8.0


@dataclass(frozen=True)
class BinSpec:
    """Histogram bins for one signal's raw scores."""

    lo: float
    hi: float
    width: float
    monotone: bool = False
    """Whether the ratio must not decrease as the score rises."""

    @property
    def count(self) -> int:
        return round((self.hi - self.lo) / self.width) + 1

    def index(self, raw: float) -> int:
        raw = min(self.hi, max(self.lo, raw))
        return round((raw - self.lo) / self.width)


@dataclass
class Table:
    """Maps a signal's raw score to a log-likelihood ratio."""

    spec: BinSpec
    llr: list[float]

    def __call__(self, raw: float) -> float:
        return self.llr[self.spec.index(raw)]


def _pav(values: list[float], weights: list[float]) -> list[float]:
    """Weighted isotonic (non-decreasing) regression, pool adjacent violators."""
    blocks: list[tuple[float, float, int]] = []  # value, weight, size
    for v, w in zip(values, weights, strict=True):
        blocks.append((v, w, 1))
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2, n2 = blocks.pop()
            v1, w1, n1 = blocks.pop()
            w = w1 + w2
            blocks.append(((v1 * w1 + v2 * w2) / w if w else (v1 + v2) / 2, w, n1 + n2))
    out: list[float] = []
    for v, _, n in blocks:
        out.extend([v] * n)
    return out


def _fit_table(
    text: list[float],
    garbage: list[float],
    spec: BinSpec,
    prior: Table | None = None,
    prior_strength: float = 0.0,
) -> Table:
    """Fit one signal's table, optionally shrunk toward a prior table.

    Each bin's ratio is a mean of its own and the prior's, the prior counting
    as ``prior_strength`` examples, so sparse bins follow the prior and
    well-observed ones their own data.
    """
    ct = [0] * spec.count
    cg = [0] * spec.count
    for x in text:
        ct[spec.index(x)] += 1
    for x in garbage:
        cg[spec.index(x)] += 1
    nt = len(text) + _SMOOTH * spec.count
    ng = len(garbage) + _SMOOTH * spec.count
    llr: list[float] = []
    for t, g in zip(ct, cg, strict=True):
        if t + g == 0:
            ratio = 0.0  # never observed: no evidence either way
        else:
            ratio = math.log((t + _SMOOTH) / nt) - math.log((g + _SMOOTH) / ng)
            ratio = max(-_LLR_LIMIT, min(_LLR_LIMIT, ratio))
        if prior is not None:
            x = spec.lo + len(llr) * spec.width
            ratio = ((t + g) * ratio + prior_strength * prior(x)) / (
                t + g + prior_strength
            )
        llr.append(ratio)
    if spec.monotone:
        llr = _pav(llr, [t + g + 1e-9 for t, g in zip(ct, cg, strict=True)])
    return Table(spec, llr)


def _fit_weights(
    rows: Sequence[Mapping[str, float]],
    labels: Sequence[int],
    signals: list[str],
    epochs: int = 200,
    rate: float = 0.5,
    l2: float = 1e-3,
) -> dict[str, float]:
    """Logistic regression with an intercept; weights kept non-negative."""
    w = dict.fromkeys(signals, 1.0)
    b = 0.0
    n = len(rows)
    for _ in range(epochs):
        grad = dict.fromkeys(signals, 0.0)
        grad_b = 0.0
        for row, y in zip(rows, labels, strict=True):
            z = b + sum(w[s] * row.get(s, 0.0) for s in signals)
            p = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
            err = p - y
            grad_b += err
            for s in signals:
                grad[s] += err * row.get(s, 0.0)
        b -= rate * grad_b / n
        for s in signals:
            w[s] = max(0.0, w[s] - rate * (grad[s] / n + l2 * w[s]))
    return w


class Calibration:
    """Per-signal tables from raw score to ratio, and combination weights."""

    def __init__(self, tables: Mapping[str, Table], weights: Mapping[str, float]):
        self.tables = dict(tables)
        self.weights = dict(weights)

    def apply(self, raw: Mapping[str, float]) -> dict[str, float]:
        """Calibrated ratios for one token's raw scores."""
        return {
            s: (self.tables[s](v) if s in self.tables else v) for s, v in raw.items()
        }

    @classmethod
    def fit(
        cls,
        text: Sequence[Mapping[str, float]],
        garbage: Sequence[Mapping[str, float]],
        specs: Mapping[str, BinSpec],
        *,
        fit_weights: bool = True,
        weight_sample: int = 20000,
        prior: Calibration | None = None,
        prior_strength: float = 0.0,
    ) -> Calibration:
        """Fit from raw scores of tokens known to be text and not text.

        With a ``prior`` calibration, each table is shrunk toward the prior's
        table for that signal by ``prior_strength`` pseudo-examples per bin.
        """
        tables = {}
        for signal, spec in specs.items():
            t = [row[signal] for row in text if signal in row]
            g = [row[signal] for row in garbage if signal in row]
            if t and g:
                p = prior.tables.get(signal) if prior is not None else None
                tables[signal] = _fit_table(t, g, spec, p, prior_strength)
        cal = cls(tables, dict.fromkeys(tables, 1.0))
        if fit_weights and tables:
            step_t = max(1, len(text) // weight_sample)
            step_g = max(1, len(garbage) // weight_sample)
            rows = [cal.apply(r) for r in text[::step_t]] + [
                cal.apply(r) for r in garbage[::step_g]
            ]
            labels = [1] * len(text[::step_t]) + [0] * len(garbage[::step_g])
            cal.weights = _fit_weights(rows, labels, sorted(tables))
        return cal

    def to_dict(self) -> dict:
        return {
            'tables': {
                s: {'spec': asdict(t.spec), 'llr': t.llr}
                for s, t in self.tables.items()
            },
            'weights': self.weights,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> Calibration:
        tables = {
            s: Table(BinSpec(**t['spec']), t['llr']) for s, t in data['tables'].items()
        }
        return cls(tables, data['weights'])

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), indent=1), encoding='utf-8')

    @classmethod
    def load(cls, path: Path) -> Calibration:
        return cls.from_dict(json.loads(path.read_text(encoding='utf-8')))


class CalibrationSet:
    """Calibrations for particular languages, and a pooled one for the rest."""

    def __init__(
        self, pooled: Calibration, by_language: Mapping[str, Calibration] | None = None
    ):
        self.pooled = pooled
        self.by_language = dict(by_language or {})

    @property
    def languages(self) -> list[str]:
        return sorted(self.by_language)

    def for_language(self, lang: str | None) -> Calibration:
        """The calibration for a language, or the pooled one."""
        if lang is None:
            return self.pooled
        return self.by_language.get(lang, self.pooled)

    def save(self, path: Path) -> None:
        data = {
            'pooled': self.pooled.to_dict(),
            'languages': {k: v.to_dict() for k, v in sorted(self.by_language.items())},
        }
        path.write_text(json.dumps(data, indent=1), encoding='utf-8')

    @classmethod
    def load(cls, path: Path) -> CalibrationSet:
        data = json.loads(path.read_text(encoding='utf-8'))
        return cls(
            Calibration.from_dict(data['pooled']),
            {k: Calibration.from_dict(v) for k, v in data['languages'].items()},
        )
