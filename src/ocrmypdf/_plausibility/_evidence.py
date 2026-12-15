# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Accumulate per-token evidence and rule on whether it is plausible text.

Every token (usually a word) carries one log-likelihood ratio per signal, in
nats: ``log P(observation | text) - log P(observation | not text)``. A signal
that has nothing to say about a token simply omits it.

The quantity being estimated is theta, the fraction of tokens that are genuine
text. Each token is modelled as drawn from a mixture: genuine with probability
theta, otherwise not. With likelihood ratio ``r`` the token's likelihood,
relative to the not-text hypothesis, is ``theta * r + (1 - theta)``. The
posterior over theta is evaluated on a fixed grid, which gives a mean and an
equal-tailed credible interval without any distributional shortcut.

Token log-likelihood ratios are quantized into bins, so an accumulator is a set
of histograms. Histograms add, so a line, a page and a document are the same
object holding more data, and merging is exact.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

_BIN = 0.25  # nats per histogram bin
_SIGNAL_CLAMP = 8.0  # no single signal may be more decisive than this
_COMBINED_CLAMP = 12.0  # nor all signals together, for one token
_GRID_SIZE = 400
DEFAULT_TEMPER = 0.5  # each token counts as half an independent observation


class Verdict(Enum):
    """A ruling on a body of evidence."""

    TEXT = 'text'
    """Credibly above the threshold."""
    NOT_TEXT = 'not_text'
    """Credibly below the threshold."""
    MIXED = 'mixed'
    """Confidently near the threshold: a blend of text and non-text."""
    UNCERTAIN = 'uncertain'
    """Too little evidence to say."""


@dataclass(frozen=True)
class BetaPrior:
    """A Beta(alpha, beta) prior on the fraction of genuine tokens."""

    alpha: float = 1.0
    beta: float = 1.0


UNIFORM = BetaPrior()


@dataclass(frozen=True)
class Ruling:
    """The posterior summary and the verdict drawn from it."""

    verdict: Verdict
    mean: float
    """Posterior mean of the fraction of genuine tokens."""
    low: float
    """Lower bound of the credible interval."""
    high: float
    """Upper bound of the credible interval."""
    tokens: int
    """Number of tokens that contributed evidence."""

    def __str__(self) -> str:
        return (
            f"{self.verdict.value} {self.mean:.2f} "
            f"[{self.low:.2f}, {self.high:.2f}] n={self.tokens}"
        )


_GRID = [(j + 0.5) / _GRID_SIZE for j in range(_GRID_SIZE)]
_LOG_GRID = [math.log(t) for t in _GRID]
_LOG_GRID_C = [math.log(1.0 - t) for t in _GRID]


def _clamp(x: float, limit: float) -> float:
    if x != x:  # NaN carries no evidence
        return 0.0
    return max(-limit, min(limit, x))


def _quantize(llr: float) -> int:
    return round(llr / _BIN)


def _token_log_lik(llr: float) -> list[float]:
    """Log of ``theta * exp(llr) + (1 - theta)`` across the grid, computed stably."""
    if llr >= 0:  # factor out exp(llr) so it cannot overflow
        e = math.exp(-llr)
        return [llr + math.log(t + (1.0 - t) * e) for t in _GRID]
    e = math.exp(llr)
    return [math.log(t * e + (1.0 - t)) for t in _GRID]


_LOG_LIK_CACHE: dict[int, list[float]] = {}


def _log_lik_for_bin(b: int) -> list[float]:
    cached = _LOG_LIK_CACHE.get(b)
    if cached is None:
        cached = _LOG_LIK_CACHE[b] = _token_log_lik(b * _BIN)
    return cached


def _posterior(hist: Counter[int], prior: BetaPrior, temper: float) -> list[float]:
    """Normalized posterior weights on the grid; token counts scaled by temper."""
    logp = [
        (prior.alpha - 1.0) * lg + (prior.beta - 1.0) * lgc
        for lg, lgc in zip(_LOG_GRID, _LOG_GRID_C, strict=True)
    ]
    for b, count in hist.items():
        if b == 0 or count == 0:
            continue  # llr 0 is flat in theta
        ll = _log_lik_for_bin(b)
        for j in range(_GRID_SIZE):
            logp[j] += temper * count * ll[j]
    peak = max(logp)
    w = [math.exp(v - peak) for v in logp]
    total = sum(w)
    return [x / total for x in w]


def _quantile(weights: list[float], q: float) -> float:
    """Quantile of the grid posterior, interpolating within the grid cell."""
    acc = 0.0
    for j, w in enumerate(weights):
        if acc + w >= q:
            frac = (q - acc) / w if w > 0 else 0.0
            return (j + frac) / _GRID_SIZE
        acc += w
    return 1.0


@dataclass(frozen=True)
class Classification:
    """A ruling on a unit, such as a line, that is all text or all not."""

    verdict: Verdict
    probability: float
    """Probability that the unit is text."""
    tokens: int

    def __str__(self) -> str:
        return f"{self.verdict.value} p={self.probability:.3f} n={self.tokens}"


def _unit_log_odds(llr: float, purity: float) -> float:
    """One token's contribution to the log odds that its unit is text.

    In a text unit a token is genuine with probability ``purity``; in a
    non-text unit, with probability ``1 - purity``. Impurity bounds what one
    stray token can do to the verdict on its line.
    """
    r = math.exp(llr)
    return math.log(purity * r + 1.0 - purity) - math.log((1.0 - purity) * r + purity)


class Evidence:
    """Accumulates per-token, per-signal evidence and rules on it.

    Args:
        weights: Multiplier for each signal's log-likelihood ratio when
            combining signals. Signals are not independent, so a weight below
            one tempers a signal that overlaps others. Unlisted signals get 1.
        temper: What each token counts for, in independent observations, when
            estimating the fraction of genuine tokens. Tokens of one document
            are correlated (same font, same scan, same damage), so treating
            them as independent makes the credible interval too narrow.
    """

    def __init__(
        self,
        weights: Mapping[str, float] | None = None,
        temper: float = DEFAULT_TEMPER,
    ):
        self.weights: dict[str, float] = dict(weights or {})
        self._temper = temper
        self._signal_hist: dict[str, Counter[int]] = {}
        self._combined: Counter[int] = Counter()
        self.tokens = 0
        self._mean: float | None = None  # cached combined posterior mean

    @property
    def temper(self) -> float:
        return self._temper

    @temper.setter
    def temper(self, value: float) -> None:
        self._temper = value
        self._mean = None

    def add_token(self, llrs: Mapping[str, float]) -> None:
        """Add one token's evidence: signal name to log-likelihood ratio."""
        combined = 0.0
        for signal, llr in llrs.items():
            llr = _clamp(llr, _SIGNAL_CLAMP)
            self._signal_hist.setdefault(signal, Counter())[_quantize(llr)] += 1
            combined += self.weights.get(signal, 1.0) * llr
        self._combined[_quantize(_clamp(combined, _COMBINED_CLAMP))] += 1
        self.tokens += 1
        self._mean = None

    def __add__(self, other: Evidence) -> Evidence:
        if self.weights != other.weights:
            raise ValueError("cannot merge evidence combined with different weights")
        if self.temper != other.temper:
            raise ValueError("cannot merge evidence with different tempering")
        out = Evidence(self.weights, self.temper)
        out._combined = self._combined + other._combined
        for src in (self._signal_hist, other._signal_hist):
            for signal, hist in src.items():
                out._signal_hist.setdefault(signal, Counter()).update(hist)
        out.tokens = self.tokens + other.tokens
        return out

    def signals(self) -> list[str]:
        """Names of the signals that have contributed evidence."""
        return sorted(self._signal_hist)

    def _hist(self, signal: str | None) -> Counter[int]:
        if signal is None:
            return self._combined
        return self._signal_hist.get(signal, Counter())

    def posterior(
        self, signal: str | None = None, prior: BetaPrior = UNIFORM
    ) -> list[float]:
        """Normalized posterior weights over the grid of theta values."""
        return _posterior(self._hist(signal), prior, self.temper)

    def rule(
        self,
        signal: str | None = None,
        *,
        prior: BetaPrior = UNIFORM,
        threshold: float = 0.5,
        credibility: float = 0.9,
        mixed_width: float = 0.4,
    ) -> Ruling:
        """Rule on the evidence.

        Args:
            signal: Rule on one signal alone; by default all signals combined.
            prior: Prior on theta, e.g. from :meth:`as_prior` of the context.
            threshold: The fraction of genuine tokens that counts as text.
            credibility: Mass of the equal-tailed credible interval.
            mixed_width: An interval straddling the threshold that is no wider
                than this is MIXED rather than UNCERTAIN.
        """
        hist = self._hist(signal)
        weights = _posterior(hist, prior, self.temper)
        mean = sum(w * t for w, t in zip(weights, _GRID, strict=True))
        tail = (1.0 - credibility) / 2.0
        low = _quantile(weights, tail)
        high = _quantile(weights, 1.0 - tail)
        if low > threshold:
            verdict = Verdict.TEXT
        elif high < threshold:
            verdict = Verdict.NOT_TEXT
        elif high - low <= mixed_width:
            verdict = Verdict.MIXED
        else:
            verdict = Verdict.UNCERTAIN
        return Ruling(verdict, mean, low, high, sum(hist.values()))

    def mean(self) -> float:
        """Posterior mean fraction of genuine tokens, all signals combined."""
        if self._mean is None:
            self._mean = self.rule().mean
        return self._mean

    def classify(
        self,
        context: Evidence | None = None,
        *,
        purity: float = 0.9,
        credibility: float = 0.9,
    ) -> Classification:
        """Rule on this evidence as one unit (a line): text, or not text.

        :meth:`rule` estimates what fraction of the tokens are text, which
        needs many tokens. A line is usually all one or all the other, so
        here the question is binary, and a few tokens can settle it.

        Args:
            context: Evidence from the surroundings (the page). Its estimated
                fraction of text is the prior probability that this unit is
                text; without context the prior is even.
            purity: Share of genuine tokens in a text unit, and of non-text
                tokens in a non-text unit.
            credibility: Probability needed to rule TEXT, or NOT_TEXT when
                taken from the other side.
        """
        prior = 0.5 if context is None else context.mean()
        prior = min(0.98, max(0.02, prior))
        log_odds = math.log(prior / (1.0 - prior))
        for b, count in self._combined.items():
            if b and count:
                log_odds += count * _unit_log_odds(b * _BIN, purity)
        probability = 1.0 / (1.0 + math.exp(-max(-50.0, min(50.0, log_odds))))
        tail = (1.0 - credibility) / 2.0
        if probability >= 1.0 - tail:
            verdict = Verdict.TEXT
        elif probability <= tail:
            verdict = Verdict.NOT_TEXT
        else:
            verdict = Verdict.UNCERTAIN
        return Classification(verdict, probability, self.tokens)

    def as_prior(self, strength: float = 4.0, signal: str | None = None) -> BetaPrior:
        """A Beta prior with this evidence's posterior mean.

        ``strength`` is the prior's worth in pseudo-tokens. Use it to rule on a
        small piece (a line) in the light of its context (the page): a low
        strength lets strong local evidence win, a high one leans on context.
        """
        weights = _posterior(self._hist(signal), UNIFORM, self.temper)
        mean = sum(w * t for w, t in zip(weights, _GRID, strict=True))
        return BetaPrior(strength * mean, strength * (1.0 - mean))
