# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for the evidence accumulator that rules on text plausibility."""

from __future__ import annotations

import pytest

from ocrmypdf._plausibility import BetaPrior, Evidence, Verdict


def _evidence(*llrs, signal='s'):
    ev = Evidence()
    for llr in llrs:
        ev.add_token({signal: llr})
    return ev


def test_empty_evidence_is_uncertain():
    r = Evidence().rule()
    assert r.verdict is Verdict.UNCERTAIN
    assert r.mean == pytest.approx(0.5, abs=0.01)
    assert r.low < 0.1
    assert r.high > 0.9
    assert r.tokens == 0


def test_strong_positive_evidence_is_text():
    r = _evidence(*[5.0] * 30).rule()
    assert r.verdict is Verdict.TEXT
    assert r.low > 0.8


def test_strong_negative_evidence_is_not_text():
    r = _evidence(*[-5.0] * 30).rule()
    assert r.verdict is Verdict.NOT_TEXT
    assert r.high < 0.2


def test_half_and_half_is_mixed():
    r = _evidence(*([5.0] * 50 + [-5.0] * 50)).rule()
    assert r.verdict is Verdict.MIXED
    assert r.mean == pytest.approx(0.5, abs=0.05)
    assert r.high - r.low < 0.3


def test_single_token_is_uncertain():
    assert _evidence(2.0).rule().verdict is Verdict.UNCERTAIN


def test_more_evidence_narrows_interval():
    widths = []
    for n in (5, 20, 80):
        r = _evidence(*[2.0] * n).rule()
        widths.append(r.high - r.low)
    assert widths[0] > widths[1] > widths[2]


def test_merge_equals_single_accumulation():
    a = _evidence(3.0, -1.0, 2.5)
    b = _evidence(-4.0, 0.5)
    merged = a + b
    together = _evidence(3.0, -1.0, 2.5, -4.0, 0.5)
    ra, rb = merged.rule(), together.rule()
    assert ra.mean == pytest.approx(rb.mean)
    assert ra.low == pytest.approx(rb.low)
    assert merged.tokens == 5


def test_merge_does_not_mutate_operands():
    a = _evidence(3.0)
    _ = a + _evidence(-3.0)
    assert a.tokens == 1


def test_combined_uses_weighted_sum_of_signals():
    ev = Evidence(weights={'a': 1.0, 'b': 0.0})
    for _ in range(30):
        ev.add_token({'a': 4.0, 'b': -4.0})
    assert ev.rule().verdict is Verdict.TEXT


def test_per_signal_ruling():
    ev = Evidence()
    for _ in range(30):
        ev.add_token({'good': 4.0, 'bad': -4.0})
    assert ev.rule(signal='good').verdict is Verdict.TEXT
    assert ev.rule(signal='bad').verdict is Verdict.NOT_TEXT
    assert set(ev.signals()) == {'good', 'bad'}


def test_signal_missing_from_token_contributes_nothing():
    ev = Evidence()
    for _ in range(30):
        ev.add_token({'a': 4.0})
    r = ev.rule(signal='b')
    assert r.verdict is Verdict.UNCERTAIN
    assert r.tokens == 0


def test_extreme_llr_is_clamped():
    # One absurd token must not outweigh many ordinary ones.
    r = _evidence(*([3.0] * 40 + [-1e9])).rule()
    assert r.verdict is Verdict.TEXT


def test_prior_from_context_pulls_suspect_line():
    page = _evidence(*[4.0] * 200)
    line = _evidence(-0.8, -0.8, 0.2)
    alone = line.rule()
    in_context = line.rule(prior=page.as_prior(strength=8))
    assert in_context.mean > alone.mean


def test_strong_line_evidence_overrides_context():
    page = _evidence(*[4.0] * 200)
    garbage_line = _evidence(*[-6.0] * 24)
    r = garbage_line.rule(prior=page.as_prior(strength=4))
    assert r.verdict is Verdict.NOT_TEXT


def test_as_prior_matches_mean():
    page = _evidence(*([4.0] * 75 + [-4.0] * 25))
    prior = page.as_prior(strength=10)
    assert isinstance(prior, BetaPrior)
    assert prior.alpha + prior.beta == pytest.approx(10)
    assert prior.alpha / 10 == pytest.approx(page.rule().mean, abs=1e-6)


def test_ruling_thresholds_configurable():
    ev = _evidence(*([4.0] * 70 + [-4.0] * 30))
    assert ev.rule().verdict is Verdict.TEXT
    assert ev.rule(threshold=0.85).verdict is not Verdict.TEXT


class TestClassify:
    """Rule on a line as a unit: all text, or all not text."""

    def test_short_strong_line_is_decided(self):
        line = _evidence(4.0, 3.5, 4.5)
        assert line.rule().verdict is Verdict.UNCERTAIN
        c = line.classify()
        assert c.verdict is Verdict.TEXT
        assert c.probability > 0.95

    def test_garbage_line(self):
        c = _evidence(-4.0, -3.0, -5.0).classify()
        assert c.verdict is Verdict.NOT_TEXT
        assert c.probability < 0.05

    def test_no_evidence_follows_context(self):
        assert Evidence().classify().probability == pytest.approx(0.5)
        page = _evidence(*[4.0] * 90 + [-4.0] * 10)
        assert Evidence().classify(context=page).probability == pytest.approx(
            0.9, abs=0.02
        )

    def test_context_lifts_weak_line(self):
        page = _evidence(*[4.0] * 200)
        line = _evidence(-0.5, 0.3)
        assert line.classify(context=page).probability > line.classify().probability

    def test_strong_garbage_overrides_text_context(self):
        page = _evidence(*[4.0] * 200)
        line = _evidence(-5.0, -6.0, -4.0, -5.0)
        assert line.classify(context=page).verdict is Verdict.NOT_TEXT

    def test_one_bad_token_does_not_condemn_line(self):
        line = _evidence(4.0, 4.0, 4.0, 4.0, 4.0, -6.0)
        assert line.classify().verdict is Verdict.TEXT


def test_adding_tokens_invalidates_cached_context():
    page = _evidence(*[4.0] * 50)
    line = _evidence(0.1)
    before = line.classify(context=page).probability
    for _ in range(200):
        page.add_token({'s': -4.0})
    assert line.classify(context=page).probability < before


class TestTemper:
    """Tokens in a document are correlated; tempering discounts each one."""

    def test_default_is_half(self):
        assert Evidence().temper == 0.5

    def test_temper_widens_interval(self):
        llrs = [3.0] * 30 + [-3.0] * 30
        full = _evidence(*llrs)
        full.temper = 1.0
        half = _evidence(*llrs)
        w_full = full.rule().high - full.rule().low
        w_half = half.rule().high - half.rule().low
        assert w_half > w_full

    def test_temper_one_counts_each_token_once(self):
        a = Evidence(temper=1.0)
        b = Evidence(temper=0.5)
        for _ in range(20):
            a.add_token({'s': 3.0})
        for _ in range(40):
            b.add_token({'s': 3.0})
        assert a.rule().low == pytest.approx(b.rule().low)

    def test_merge_requires_same_temper(self):
        with pytest.raises(ValueError):
            Evidence(temper=1.0) + Evidence(temper=0.5)
