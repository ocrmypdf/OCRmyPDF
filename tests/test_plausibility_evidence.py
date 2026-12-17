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
        page = _page(90, 5, 4.0) + _page(10, 5, -4.0)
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


def _page(lines, per_line, llr, signal='s'):
    ev = Evidence()
    for _ in range(lines):
        ev.add_line([{signal: llr}] * per_line)
    return ev


class TestLines:
    """Tokens of one line are correlated; each line is one observation."""

    def test_longer_lines_do_not_narrow_interval(self):
        short, long = _page(10, 20, 3.0), _page(10, 40, 3.0)
        assert short.rule().low == pytest.approx(long.rule().low, abs=0.02)

    def test_more_lines_narrow_interval(self):
        few, many = _page(10, 20, 3.0), _page(40, 20, 3.0)
        assert many.rule().low > few.rule().low

    def test_half_garbage_lines_is_mixed(self):
        page = _page(20, 10, 4.0) + _page(20, 10, -4.0)
        r = page.rule()
        assert r.verdict is Verdict.MIXED
        assert r.mean == pytest.approx(0.5, abs=0.05)
        assert r.lines == 40
        assert r.tokens == 400

    def test_stray_bad_token_does_not_make_line_garbage(self):
        page = Evidence()
        for _ in range(20):
            page.add_line([{'s': 4.0}] * 9 + [{'s': -6.0}])
        r = page.rule()
        assert r.verdict is Verdict.TEXT
        assert r.mean > 0.85

    def test_add_line_equals_merged_lines(self):
        rows = [[{'s': 3.0}, {'s': -1.0}], [{'s': -4.0}] * 3, [{'s': 0.5}]]
        together = Evidence()
        for row in rows:
            together.add_line(row)
        merged = Evidence()
        for row in rows:
            one = Evidence()
            one.add_line(row)
            merged = merged + one
        assert merged.rule() == together.rule()
        assert merged.lines == 3

    def test_add_token_is_a_one_token_line(self):
        a, b = Evidence(), Evidence()
        a.add_token({'s': 2.0})
        b.add_line([{'s': 2.0}])
        assert a.rule() == b.rule()
        assert a.lines == 1

    def test_per_signal_ruling_is_by_line(self):
        page = _page(10, 30, 3.0, signal='a')
        r = page.rule(signal='a')
        assert r.lines == 10
        assert r.tokens == 300

    def test_merge_requires_same_purity(self):
        with pytest.raises(ValueError):
            Evidence(purity=0.9) + Evidence(purity=0.8)


class TestDefaultPrior:
    """Pages tend to be all text or all not; the default prior says so."""

    def test_default_prior_is_jeffreys(self):
        assert Evidence.rule.__kwdefaults__['prior'] == BetaPrior(0.5, 0.5)

    def test_few_clean_lines_are_text(self):
        assert _page(3, 5, 4.0).rule().verdict is Verdict.TEXT

    def test_few_garbage_lines_are_not_text(self):
        assert _page(3, 5, -4.0).rule().verdict is Verdict.NOT_TEXT

    def test_as_prior_agrees_with_rule(self):
        page = _page(6, 5, 4.0) + _page(2, 5, -4.0)
        prior = page.as_prior(strength=10)
        assert prior.alpha / 10 == pytest.approx(page.rule().mean, abs=1e-6)
