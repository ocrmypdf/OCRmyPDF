# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Accumulate per-token evidence and rule on whether it is plausible text.

Every token (usually a word) carries one log-likelihood ratio per signal, in
nats: ``log P(observation | text) - log P(observation | not text)``. A signal
that has nothing to say about a token simply omits it.

Tokens are not independent. The words of one line share a font, a region of
the scan and, when something went wrong, the same damage. So the unit of
observation is the line. The quantity being estimated is theta, the fraction of
lines that are text. Each line is text with probability theta; within a text
line each token is genuine with probability ``purity``, and within a non-text
line each token is genuine with probability ``1 - purity``. That reduces a
line's tokens to one log-likelihood ratio ``lam`` for the line as a whole, and
the line's likelihood, relative to the not-text hypothesis, is
``theta * exp(lam) + (1 - theta)``. The posterior over theta is evaluated on a
fixed grid, which gives a mean and an equal-tailed credible interval without
any distributional shortcut.

Line log-likelihood ratios are quantized into bins, so an accumulator is a set
of histograms. Histograms add, so a line, a page and a document are the same
object holding more data, and merging is exact.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum

_BIN = 0.25  # nats per histogram bin
_SIGNAL_CLAMP = 8.0  # no single signal may be more decisive than this
_COMBINED_CLAMP = 12.0  # nor all signals together, for one token
_LINE_CLAMP = 40.0  # nor one line, however long
_GRID_SIZE = 400
DEFAULT_PURITY = 0.9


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
JEFFREYS = BetaPrior(0.5, 0.5)
"""The default prior. It leans towards the ends: a page is usually all text, or
none of it is."""


@dataclass(frozen=True)
class Ruling:
    """The posterior summary and the verdict drawn from it."""

    verdict: Verdict
    mean: float
    """Posterior mean of the fraction of lines that are text."""
    low: float
    """Lower bound of the credible interval."""
    high: float
    """Upper bound of the credible interval."""
    tokens: int
    """Number of tokens that contributed evidence."""
    lines: int
    """Number of lines that contributed evidence."""

    def __str__(self) -> str:
        return (
            f"{self.verdict.value} {self.mean:.2f} "
            f"[{self.low:.2f}, {self.high:.2f}] lines={self.lines} n={self.tokens}"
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


def _posterior(hist: Counter[int], prior: BetaPrior) -> list[float]:
    """Normalized posterior weights on the grid, from a histogram of line bins."""
    logp = [
        (prior.alpha - 1.0) * lg + (prior.beta - 1.0) * lgc
        for lg, lgc in zip(_LOG_GRID, _LOG_GRID_C, strict=True)
    ]
    for b, count in hist.items():
        if b == 0 or count == 0:
            continue  # llr 0 is flat in theta
        ll = _log_lik_for_bin(b)
        for j in range(_GRID_SIZE):
            logp[j] += count * ll[j]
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
    """Accumulates per-token, per-signal evidence, line by line, and rules on it.

    Args:
        weights: Multiplier for each signal's log-likelihood ratio when
            combining signals. Signals are not independent, so a weight below
            one tempers a signal that overlaps others. Unlisted signals get 1.
        purity: Share of genuine tokens in a text line, and of non-text tokens
            in a non-text line. It bounds what one token can say about its
            line: at 0.9, no token is worth more than 9 to 1.
    """

    def __init__(
        self,
        weights: Mapping[str, float] | None = None,
        purity: float = DEFAULT_PURITY,
    ):
        self.weights: dict[str, float] = dict(weights or {})
        self.purity = purity
        self._token_hist: Counter[int] = Counter()  # combined, per token
        self._line_hist: Counter[int] = Counter()  # combined, per line
        self._signal_lines: dict[str, Counter[int]] = {}
        self._signal_tokens: Counter[str] = Counter()
        self.tokens = 0
        self.lines = 0
        self._mean: float | None = None  # cached combined posterior mean

    def add_line(self, tokens: Iterable[Mapping[str, float]]) -> None:
        """Add one line: for each token, signal name to log-likelihood ratio."""
        line = 0.0
        per_signal: dict[str, float] = {}
        n = 0
        for llrs in tokens:
            combined = 0.0
            for signal, llr in llrs.items():
                llr = _clamp(llr, _SIGNAL_CLAMP)
                per_signal[signal] = per_signal.get(signal, 0.0) + _unit_log_odds(
                    llr, self.purity
                )
                self._signal_tokens[signal] += 1
                combined += self.weights.get(signal, 1.0) * llr
            b = _quantize(_clamp(combined, _COMBINED_CLAMP))
            self._token_hist[b] += 1
            line += _unit_log_odds(b * _BIN, self.purity)
            n += 1
        if n == 0:
            return
        self._line_hist[_quantize(_clamp(line, _LINE_CLAMP))] += 1
        for signal, lam in per_signal.items():
            self._signal_lines.setdefault(signal, Counter())[
                _quantize(_clamp(lam, _LINE_CLAMP))
            ] += 1
        self.tokens += n
        self.lines += 1
        self._mean = None

    def add_token(self, llrs: Mapping[str, float]) -> None:
        """Add one token as a line of its own."""
        self.add_line([llrs])

    def __add__(self, other: Evidence) -> Evidence:
        if self.weights != other.weights:
            raise ValueError("cannot merge evidence combined with different weights")
        if self.purity != other.purity:
            raise ValueError("cannot merge evidence with different purity")
        out = Evidence(self.weights, self.purity)
        out._token_hist = self._token_hist + other._token_hist
        out._line_hist = self._line_hist + other._line_hist
        for src in (self._signal_lines, other._signal_lines):
            for signal, hist in src.items():
                out._signal_lines.setdefault(signal, Counter()).update(hist)
        out._signal_tokens = self._signal_tokens + other._signal_tokens
        out.tokens = self.tokens + other.tokens
        out.lines = self.lines + other.lines
        return out

    def signals(self) -> list[str]:
        """Names of the signals that have contributed evidence."""
        return sorted(self._signal_lines)

    def _hist(self, signal: str | None) -> Counter[int]:
        if signal is None:
            return self._line_hist
        return self._signal_lines.get(signal, Counter())

    def posterior(
        self, signal: str | None = None, prior: BetaPrior = JEFFREYS
    ) -> list[float]:
        """Normalized posterior weights over the grid of theta values."""
        return _posterior(self._hist(signal), prior)

    def rule(
        self,
        signal: str | None = None,
        *,
        prior: BetaPrior = JEFFREYS,
        threshold: float = 0.5,
        credibility: float = 0.9,
        mixed_width: float = 0.4,
    ) -> Ruling:
        """Rule on the evidence.

        Args:
            signal: Rule on one signal alone; by default all signals combined.
            prior: Prior on theta, e.g. from :meth:`as_prior` of the context.
            threshold: The fraction of text lines that counts as text.
            credibility: Mass of the equal-tailed credible interval.
            mixed_width: An interval straddling the threshold that is no wider
                than this is MIXED rather than UNCERTAIN.
        """
        hist = self._hist(signal)
        weights = _posterior(hist, prior)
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
        tokens = self.tokens if signal is None else self._signal_tokens[signal]
        return Ruling(verdict, mean, low, high, tokens, sum(hist.values()))

    def mean(self) -> float:
        """Posterior mean fraction of text lines, all signals combined."""
        if self._mean is None:
            self._mean = self.rule().mean
        return self._mean

    def classify(
        self,
        context: Evidence | None = None,
        *,
        credibility: float = 0.9,
    ) -> Classification:
        """Rule on this evidence as one unit (a line): text, or not text.

        :meth:`rule` estimates what fraction of the lines are text, which
        needs many lines. Here the question is whether all of this evidence,
        taken as one unit, is text, and a few tokens can settle it.

        Args:
            context: Evidence from the surroundings (the page). Its estimated
                fraction of text lines is the prior probability that this unit
                is text; without context the prior is even.
            credibility: Probability needed to rule TEXT, or NOT_TEXT when
                taken from the other side.
        """
        prior = 0.5 if context is None else context.mean()
        prior = min(0.98, max(0.02, prior))
        log_odds = math.log(prior / (1.0 - prior))
        for b, count in self._token_hist.items():
            if b and count:
                log_odds += count * _unit_log_odds(b * _BIN, self.purity)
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

        ``strength`` is the prior's worth in pseudo-lines. Use it to rule on a
        small piece in the light of its context (the page): a low strength
        lets strong local evidence win, a high one leans on context.
        """
        weights = _posterior(self._hist(signal), JEFFREYS)
        mean = sum(w * t for w, t in zip(weights, _GRID, strict=True))
        return BetaPrior(strength * mean, strength * (1.0 - mean))
