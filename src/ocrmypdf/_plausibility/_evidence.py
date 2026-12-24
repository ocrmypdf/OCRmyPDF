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
line with probability ``1 - purity``. That reduces a line's tokens to one
log-likelihood ratio ``lam`` for the line as a whole, and the line's
likelihood, relative to the not-text hypothesis, is
``theta * exp(lam) + (1 - theta)``. The posterior over theta is evaluated on a
fixed grid, which gives a mean and an equal-tailed credible interval without
any distributional shortcut. Line log-likelihood ratios are quantized into
bins, so the evidence is a histogram; histograms add, so a line, a page and a
document are the same object holding more data, and merging is exact.

Word accuracy, phi, is estimated separately, with theta as a nuisance
parameter. Within a text line each token is genuine with probability phi and
otherwise misread; a misread can carry its own likelihood ratio, since it
looks nearly like a word, not like garbage. The joint posterior over phi and
theta is evaluated on a grid: for each phi, a histogram of the lines'
log-likelihood ratios, except that lines decisive at that phi are only counted
and summed. Whether lines are text is not judged with this model, so that
"text riddled with misreads" is never an excuse for garbage.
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
_ACC_SIZE = 64  # points on the word accuracy grid
_ACC_WORST = 0.9  # highest word error rate on the grid
_ACC_BEST_ERROR = 0.005
# A line this decisive, at a given accuracy, needs no histogram there: its
# likelihood separates into log(theta) or log(1 - theta) plus a constant, to
# within 1e-2 nats even at the edge of the theta grid.
_DECIDED = 12.0
_FINE = 1024  # quantization of decided lines' sums, per nat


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


# A coarser theta grid for the joint posterior with word accuracy, in which
# theta is a nuisance parameter
_COARSE_SIZE = 100
_CGRID = [(j + 0.5) / _COARSE_SIZE for j in range(_COARSE_SIZE)]
_LOG_CGRID = [math.log(t) for t in _CGRID]
_LOG_CGRID_C = [math.log(1.0 - t) for t in _CGRID]
_COARSE_CACHE: dict[int, list[float]] = {}


def _coarse_log_lik_for_bin(b: int) -> list[float]:
    cached = _COARSE_CACHE.get(b)
    if cached is None:
        llr = b * _BIN
        cached = _COARSE_CACHE[b] = [_log_mix(llr, t) for t in _CGRID]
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


# Word accuracy grid: error rates evenly spaced in log from 90% to 0.5%, since
# the difference between 99% and 98% accuracy matters as much as between 60%
# and 80%. The prior is uniform in the log of the error rate, so every point
# has equal weight: a text line is not presumed to be riddled with misreads,
# which would explain garbage as well as garbage does.
_ACC_GRID = [
    1.0 - _ACC_WORST * (_ACC_BEST_ERROR / _ACC_WORST) ** (k / (_ACC_SIZE - 1))
    for k in range(_ACC_SIZE)
]
_ACC_EDGES = (
    [_ACC_WORST]
    + [(a + b) / 2 for a, b in zip(_ACC_GRID, _ACC_GRID[1:], strict=False)]
    + [1.0]
)


def _cell_quantile(weights: list[float], edges: list[float], q: float) -> float:
    """Quantile of a posterior on grid cells, interpolating within the cell."""
    acc = 0.0
    for j, w in enumerate(weights):
        if acc + w >= q:
            frac = (q - acc) / w if w > 0 else 0.0
            return edges[j] + frac * (edges[j + 1] - edges[j])
        acc += w
    return edges[-1]


def _log_mix(llr: float, p: float) -> float:
    """Log of ``p * exp(llr) + (1 - p)``, computed stably."""
    if llr >= 0:
        return llr + math.log(p + (1.0 - p) * math.exp(-llr))
    return math.log(p * math.exp(llr) + (1.0 - p))


def _logaddexp(x: float, y: float) -> float:
    hi, lo = (x, y) if x >= y else (y, x)
    return hi + math.log1p(math.exp(lo - hi))


_ACC_TERMS_CACHE: dict[tuple[int, int | None, float], list[float]] = {}


def _acc_terms(b: int, m: int | None, purity: float) -> list[float]:
    """A token's contribution to its line's log odds, for each accuracy.

    ``b`` is the token's quantized log-likelihood ratio, genuine against
    garbage; ``m``, genuine against misread, or None to take a misread for
    garbage. In a text line a token is genuine with probability phi, and
    otherwise misread; in a non-text line, genuine with probability
    ``1 - purity``, and otherwise garbage. Relative to garbage, a misread's
    likelihood ratio is ``exp(g - m)``.
    """
    key = (b, m, purity)
    cached = _ACC_TERMS_CACHE.get(key)
    if cached is None:
        g = b * _BIN
        misread = 0.0 if m is None else g - m * _BIN
        not_text = _log_mix(g, 1.0 - purity)
        cached = _ACC_TERMS_CACHE[key] = [
            _logaddexp(math.log(phi) + g, math.log1p(-phi) + misread) - not_text
            for phi in _ACC_GRID
        ]
    return cached


def _joint(
    slices: list[Counter[int]],
    text_lines: list[int],
    text_lam: list[int],
    garbage_lines: list[int],
    prior: BetaPrior,
    acc_prior: list[float] | None = None,
) -> list[list[float]]:
    """Normalized joint posterior weights: one row of theta per accuracy.

    At each accuracy, ``slices`` hold the undecided lines; decided text lines
    contribute ``log(theta)`` each plus their summed log odds, ``text_lam``,
    in units of 1/_FINE nats; decided garbage lines contribute
    ``log(1 - theta)`` each. ``acc_prior`` is the prior weight of each
    accuracy, by default equal.
    """
    rows = []
    for k, hist in enumerate(slices):
        a = prior.alpha - 1.0 + text_lines[k]
        b = prior.beta - 1.0 + garbage_lines[k]
        shift = text_lam[k] / _FINE
        if acc_prior is not None:
            shift += math.log(max(acc_prior[k], 1e-300))
        logp = [
            a * lg + b * lgc + shift
            for lg, lgc in zip(_LOG_CGRID, _LOG_CGRID_C, strict=True)
        ]
        for bin_, count in hist.items():
            if bin_ == 0 or count == 0:
                continue
            ll = _coarse_log_lik_for_bin(bin_)
            logp = [v + count * x for v, x in zip(logp, ll, strict=True)]
        rows.append(logp)
    peak = max(max(row) for row in rows)
    w = [[math.exp(v - peak) for v in row] for row in rows]
    total = sum(sum(row) for row in w)
    return [[x / total for x in row] for row in w]


@dataclass(frozen=True)
class Estimate:
    """A posterior mean with an equal-tailed credible interval."""

    mean: float
    low: float
    high: float

    def __str__(self) -> str:
        return f"{self.mean:.3f} [{self.low:.3f}, {self.high:.3f}]"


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


class _Grid:
    """Line evidence at each point of the word accuracy grid, for one model."""

    def __init__(self) -> None:
        # Undecided lines: a histogram for each point of the accuracy grid
        self.hists: list[Counter[int]] = [Counter() for _ in _ACC_GRID]
        # Lines decided at each point of the accuracy grid
        self.text_lines = [0] * _ACC_SIZE
        self.text_lam = [0] * _ACC_SIZE
        self.garbage_lines = [0] * _ACC_SIZE
        self._cache: dict[BetaPrior, list[list[float]]] = {}

    def add(self, acc: list[float]) -> None:
        for k, lam in enumerate(acc):
            if lam >= _DECIDED:
                self.text_lines[k] += 1
                self.text_lam[k] += round(lam * _FINE)
            elif lam <= -_DECIDED:
                self.garbage_lines[k] += 1
            else:
                self.hists[k][_quantize(lam)] += 1
        self._cache.clear()

    def __add__(self, other: _Grid) -> _Grid:
        out = _Grid()
        out.hists = [a + b for a, b in zip(self.hists, other.hists, strict=True)]
        for name in ('text_lines', 'text_lam', 'garbage_lines'):
            mine, theirs = getattr(self, name), getattr(other, name)
            setattr(out, name, [a + b for a, b in zip(mine, theirs, strict=True)])
        return out

    def joint(
        self, prior: BetaPrior, acc_prior: list[float] | None = None
    ) -> list[list[float]]:
        if acc_prior is not None:
            return _joint(
                self.hists,
                self.text_lines,
                self.text_lam,
                self.garbage_lines,
                prior,
                acc_prior,
            )
        cached = self._cache.get(prior)
        if cached is None:
            cached = self._cache[prior] = _joint(
                self.hists, self.text_lines, self.text_lam, self.garbage_lines, prior
            )
        return cached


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
        # Combined, per line. Whether lines are text is judged at a fixed
        # purity; word accuracy, jointly with the fraction of text lines.
        self._line_hist: Counter[int] = Counter()
        self._read = _Grid()
        self._signal_lines: dict[str, Counter[int]] = {}
        self._signal_tokens: Counter[str] = Counter()
        self.tokens = 0
        self.lines = 0

    def add_line(
        self,
        tokens: Iterable[Mapping[str, float]],
        misread: Iterable[float] | None = None,
    ) -> None:
        """Add one line.

        Args:
            tokens: For each token, signal name to log-likelihood ratio of
                genuine text against garbage.
            misread: For each token, the combined log-likelihood ratio of a
                genuine word against a misread one. Without it, a misread is
                taken to look like garbage, and word accuracy is overstated
                when misreads look nearly like words.
        """
        tokens = list(tokens)
        ms: list[int | None]
        if misread is None:
            ms = [None] * len(tokens)
        else:
            ms = [_quantize(_clamp(x, _COMBINED_CLAMP)) for x in misread]
            if len(ms) != len(tokens):
                raise ValueError("need one misread ratio per token")
        line = 0.0
        read = [0.0] * _ACC_SIZE
        per_signal: dict[str, float] = {}
        n = 0
        for llrs, m in zip(tokens, ms, strict=True):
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
            terms = _acc_terms(b, m, self.purity)
            read = [a + t for a, t in zip(read, terms, strict=True)]
            n += 1
        if n == 0:
            return
        self._line_hist[_quantize(_clamp(line, _LINE_CLAMP))] += 1
        self._read.add(read)
        for signal, lam in per_signal.items():
            self._signal_lines.setdefault(signal, Counter())[
                _quantize(_clamp(lam, _LINE_CLAMP))
            ] += 1
        self.tokens += n
        self.lines += 1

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
        out._read = self._read + other._read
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

    def posterior(
        self, signal: str | None = None, prior: BetaPrior = JEFFREYS
    ) -> list[float]:
        """Normalized posterior weights over the grid of theta values."""
        if signal is None:
            return _posterior(self._line_hist, prior)
        return _posterior(self._signal_lines.get(signal, Counter()), prior)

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
        weights = self.posterior(signal, prior)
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
        if signal is None:
            tokens, lines = self.tokens, self.lines
        else:
            tokens = self._signal_tokens[signal]
            lines = sum(self._signal_lines.get(signal, Counter()).values())
        return Ruling(verdict, mean, low, high, tokens, lines)

    def mean(self) -> float:
        """Posterior mean fraction of text lines, all signals combined."""
        return self.rule().mean

    def accuracy(
        self,
        *,
        prior: BetaPrior = JEFFREYS,
        context: Evidence | None = None,
        credibility: float = 0.9,
    ) -> Estimate:
        """Word accuracy: the share of genuine words within text lines.

        Garbage lines, such as OCR of a picture, lower the fraction of text
        lines but not this; misread words within text lines lower this.

        Args:
            prior: Prior on the fraction of text lines.
            context: Evidence from the surroundings; its posterior word
                accuracy is the prior here.
            credibility: Mass of the equal-tailed credible interval.
        """
        acc_prior = None
        if context is not None:
            acc_prior = [sum(row) for row in context._read.joint(JEFFREYS)]
        weights = [sum(row) for row in self._read.joint(prior, acc_prior)]
        mean = sum(w * phi for w, phi in zip(weights, _ACC_GRID, strict=True))
        tail = (1.0 - credibility) / 2.0
        return Estimate(
            mean,
            _cell_quantile(weights, _ACC_EDGES, tail),
            _cell_quantile(weights, _ACC_EDGES, 1.0 - tail),
        )

    def overall_accuracy(self, *, credibility: float = 0.9) -> Estimate:
        """The share of correct words over all lines.

        The fraction of text lines, as :meth:`rule` estimates it, times word
        accuracy, as :meth:`accuracy` estimates it, with their posteriors
        taken as independent. This counts both garbage lines and misread
        words against the OCR, so it is the figure to report to users.

        Args:
            credibility: Mass of the equal-tailed credible interval.
        """
        theta = self.posterior()
        phi = [sum(row) for row in self._read.joint(JEFFREYS)]
        cells = sorted(
            (t * p, wt * wp)
            for t, wt in zip(_GRID, theta, strict=True)
            if wt > 1e-12
            for p, wp in zip(_ACC_GRID, phi, strict=True)
            if wp > 1e-12
        )
        total = sum(w for _, w in cells)
        mean = sum(v * w for v, w in cells) / total
        tail = (1.0 - credibility) / 2.0
        low = high = cells[-1][0]
        seen = 0.0
        found_low = False
        for value, weight in cells:
            seen += weight / total
            if not found_low and seen >= tail:
                low, found_low = value, True
            if seen >= 1.0 - tail:
                high = value
                break
        return Estimate(mean, low, high)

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
        mean = self.rule(signal).mean
        return BetaPrior(strength * mean, strength * (1.0 - mean))
