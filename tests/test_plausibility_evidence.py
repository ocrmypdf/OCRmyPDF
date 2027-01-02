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
    r = (_page(50, 4, 5.0) + _page(50, 4, -5.0)).rule()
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
    page = _page(50, 4, 4.0)
    garbage_line = _page(24, 4, -6.0)
    r = garbage_line.rule(prior=page.as_prior(strength=4))
    assert r.verdict is Verdict.NOT_TEXT


def test_fragment_takes_word_accuracy_from_context():
    # Garbage alone cannot say how accurate the text lines would be
    page = _lines(40, 9, 1)
    garbage = _page(6, 4, -6.0)
    alone = garbage.accuracy()
    in_context = garbage.accuracy(context=page)
    assert in_context.high - in_context.low < alone.high - alone.low
    assert in_context.mean == pytest.approx(page.accuracy().mean, abs=0.03)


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


def _lines(n, good, bad, good_llr=4.0, bad_llr=-4.0):
    ev = Evidence()
    for _ in range(n):
        ev.add_line([{'s': good_llr}] * good + [{'s': bad_llr}] * bad)
    return ev


class TestAccuracy:
    """Word accuracy: the share of genuine words within text lines."""

    def test_clean_lines_are_accurate(self):
        a = _lines(30, 10, 0).accuracy()
        assert a.mean > 0.95
        assert a.low > 0.9

    def test_one_misread_in_ten(self):
        ev = _lines(30, 9, 1)
        a = ev.accuracy()
        assert a.mean == pytest.approx(0.9, abs=0.04)
        assert a.low < 0.9 < a.high
        assert ev.rule().verdict is Verdict.TEXT

    def test_three_misreads_in_ten(self):
        ev = _lines(30, 7, 3)
        assert ev.accuracy().mean == pytest.approx(0.7, abs=0.06)
        assert ev.rule().mean > 0.8

    def test_misreads_lower_accuracy_more_than_lines(self):
        clean, misread = _lines(30, 10, 0), _lines(30, 8, 2)
        assert clean.accuracy().mean - misread.accuracy().mean > 0.1
        assert clean.rule().mean - misread.rule().mean < 0.1

    def test_garbage_lines_do_not_lower_accuracy(self):
        ev = _lines(20, 10, 0) + _lines(20, 0, 10)
        assert ev.rule().mean == pytest.approx(0.5, abs=0.06)
        assert ev.accuracy().mean > 0.93

    def test_no_evidence_is_vague(self):
        a = Evidence().accuracy()
        assert a.low < 0.6
        assert a.high > 0.95

    def test_merge_is_exact(self):
        a, b = _lines(5, 9, 1), _lines(7, 6, 4)
        together = Evidence()
        for ev_lines in ((5, 9, 1), (7, 6, 4)):
            n, good, bad = ev_lines
            for _ in range(n):
                together.add_line([{'s': 4.0}] * good + [{'s': -4.0}] * bad)
        assert (a + b).accuracy() == together.accuracy()

    def test_more_lines_narrow_interval(self):
        few, many = _lines(5, 9, 1).accuracy(), _lines(80, 9, 1).accuracy()
        assert many.high - many.low < few.high - few.low


class TestMisreadEvidence:
    """A misread word looks nearly like a word: it needs its own likelihood."""

    @staticmethod
    def _misread_lines(n, good, bad, misread_info=True):
        ev = Evidence()
        for _ in range(n):
            # A misread scores mildly positive against garbage, but clearly
            # negative against a genuine word
            tokens = [{'s': 4.0}] * good + [{'s': 0.5}] * bad
            misread = [3.0] * good + [-3.0] * bad
            ev.add_line(tokens, misread=misread if misread_info else None)
        return ev

    def test_misreads_counted_with_their_evidence(self):
        a = self._misread_lines(30, 7, 3).accuracy()
        assert a.mean == pytest.approx(0.7, abs=0.06)

    def test_mostly_misread_lines_read_below_half(self):
        """A poor scan can be mostly misread; accuracy is not floored at 0.5."""
        a = self._misread_lines(30, 3, 7).accuracy()
        assert a.mean == pytest.approx(0.3, abs=0.08)

    @pytest.mark.parametrize(('good', 'bad'), [(0, 10), (1, 9), (2, 8)])
    def test_interval_contains_the_mean_when_little_is_right(self, good, bad):
        a = self._misread_lines(30, good, bad).accuracy()
        assert a.low < a.mean < a.high < 0.5

    def test_misreads_pass_as_words_without_it(self):
        assert self._misread_lines(30, 7, 3, misread_info=False).accuracy().mean > 0.8

    def test_lines_with_misreads_are_text(self):
        r = self._misread_lines(30, 7, 3).rule()
        assert r.verdict is Verdict.TEXT

    def test_misread_evidence_does_not_change_ruling(self):
        # Whether lines are text is judged without it: "text riddled with
        # misreads" must not become an excuse for garbage.
        with_info = self._misread_lines(30, 7, 3)
        without = self._misread_lines(30, 7, 3, misread_info=False)
        assert with_info.rule() == without.rule()
        assert with_info.mean() == without.mean()

    def test_misread_must_match_tokens(self):
        with pytest.raises(ValueError):
            Evidence().add_line([{'s': 1.0}], misread=[1.0, 2.0])

    def test_merge_is_exact(self):
        a, b = self._misread_lines(4, 7, 3), self._misread_lines(6, 9, 1)
        together = Evidence()
        for n, good, bad in ((4, 7, 3), (6, 9, 1)):
            for _ in range(n):
                together.add_line(
                    [{'s': 4.0}] * good + [{'s': 0.5}] * bad,
                    misread=[3.0] * good + [-3.0] * bad,
                )
        assert (a + b).accuracy() == together.accuracy()


class TestOverallAccuracy:
    """The share of correct words over all lines: text lines times accuracy."""

    def test_mean_is_text_fraction_times_word_accuracy(self):
        ev = Evidence()
        for _ in range(20):
            ev.add_line([{'s': 4.0}] * 8, misread=[4.0] * 7 + [-4.0])
        for _ in range(5):
            ev.add_line([{'s': -4.0}] * 8, misread=[-4.0] * 8)
        overall = ev.overall_accuracy()
        expected = ev.rule().mean * ev.accuracy().mean
        assert overall.mean == pytest.approx(expected, abs=1e-6)
        assert overall.low < overall.mean < overall.high

    def test_garbage_scores_low(self):
        ev = Evidence()
        for _ in range(20):
            ev.add_line([{'s': -4.0}] * 8, misread=[-4.0] * 8)
        assert ev.overall_accuracy().high < 0.2
