# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for fitting signal calibration from labelled examples."""

from __future__ import annotations

import random

import pytest

from ocrmypdf._plausibility._calibration import (
    BinSpec,
    Calibration,
    CalibrationSet,
    Table,
)


def _gaussian_samples(n, mean, signal='a', seed=0):
    rng = random.Random(seed)
    return [{signal: rng.gauss(mean, 1.0)} for _ in range(n)]


def test_table_lookup_and_clamp():
    t = Table(BinSpec(lo=-1.0, hi=1.0, width=1.0), [-2.0, 0.0, 3.0])
    assert t(-1.0) == -2.0
    assert t(0.2) == 0.0
    assert t(0.9) == 3.0
    assert t(50.0) == 3.0
    assert t(-50.0) == -2.0


def test_fit_recovers_direction_and_magnitude():
    text = _gaussian_samples(20000, 1.0, seed=1)
    garbage = _gaussian_samples(20000, -1.0, seed=2)
    cal = Calibration.fit(
        text, garbage, {'a': BinSpec(-4, 4, 0.5, monotone=True)}, fit_weights=False
    )
    # For unit Gaussians at +1 and -1 the true log-likelihood ratio is 2x
    assert cal.tables['a'](0.0) == pytest.approx(0.0, abs=0.3)
    assert cal.tables['a'](1.0) == pytest.approx(2.0, abs=0.5)
    assert cal.tables['a'](-1.0) == pytest.approx(-2.0, abs=0.5)


def test_monotone_fit_is_monotone():
    text = _gaussian_samples(300, 0.5, seed=3)
    garbage = _gaussian_samples(300, -0.5, seed=4)
    cal = Calibration.fit(
        text, garbage, {'a': BinSpec(-4, 4, 0.25, monotone=True)}, fit_weights=False
    )
    values = cal.tables['a'].llr
    assert values == sorted(values)


def test_sparse_bins_shrink_toward_zero():
    text = [{'a': 3.0}] * 2 + [{'a': 0.0}] * 5000
    garbage = [{'a': 0.0}] * 5000
    cal = Calibration.fit(text, garbage, {'a': BinSpec(-4, 4, 1.0)}, fit_weights=False)
    assert 0 < cal.tables['a'](3.0) < 2.0


def test_redundant_signals_share_weight():
    rng = random.Random(5)
    text, garbage = [], []
    for label, mean in ((text, 1.0), (garbage, -1.0)):
        for _ in range(5000):
            x = rng.gauss(mean, 1.0)
            label.append({'a': x, 'b': x, 'c': rng.gauss(mean, 1.0)})
    specs = {k: BinSpec(-4, 4, 0.5, monotone=True) for k in 'abc'}
    cal = Calibration.fit(text, garbage, specs)
    assert cal.weights['a'] + cal.weights['b'] == pytest.approx(
        cal.weights['c'], abs=0.3
    )


def test_unknown_signal_passes_through_unchanged():
    cal = Calibration({}, {})
    assert cal.apply({'x': 1.5}) == {'x': 1.5}


def test_roundtrip(tmp_path):
    text = _gaussian_samples(500, 1.0, seed=6)
    garbage = _gaussian_samples(500, -1.0, seed=7)
    cal = Calibration.fit(text, garbage, {'a': BinSpec(-4, 4, 0.5)})
    path = tmp_path / 'cal.json'
    cal.save(path)
    loaded = Calibration.load(path)
    assert loaded.apply({'a': 0.7}) == cal.apply({'a': 0.7})
    assert loaded.weights == cal.weights


class TestCalibrationSet:
    """Separate calibrations per language, with a pooled fallback."""

    @staticmethod
    def _cal(shift):
        text = _gaussian_samples(2000, shift + 1.0, seed=8)
        garbage = _gaussian_samples(2000, shift - 1.0, seed=9)
        return Calibration.fit(text, garbage, {'a': BinSpec(-4, 4, 0.5)})

    def test_language_falls_back_to_pooled(self):
        pooled, eng = self._cal(0.0), self._cal(2.0)
        cals = CalibrationSet(pooled, {'eng': eng})
        assert cals.for_language('eng') is eng
        assert cals.for_language('fra') is pooled
        assert cals.for_language(None) is pooled

    def test_roundtrip(self, tmp_path):
        cals = CalibrationSet(self._cal(0.0), {'eng': self._cal(2.0)})
        path = tmp_path / 'cals.json'
        cals.save(path)
        loaded = CalibrationSet.load(path)
        for lang in ('eng', 'fra'):
            assert loaded.for_language(lang).apply({'a': 0.7}) == cals.for_language(
                lang
            ).apply({'a': 0.7})
        assert loaded.languages == ['eng']


def test_sparse_fit_shrinks_toward_prior():
    """With few examples, a fit stays near a prior calibration, not at zero."""
    spec = {'a': BinSpec(-4, 4, 0.5)}
    prior = Calibration.fit(
        _gaussian_samples(20000, 1.0, seed=10),
        _gaussian_samples(20000, -1.0, seed=11),
        spec,
        fit_weights=False,
    )
    text = _gaussian_samples(5, 1.0, seed=12)
    garbage = _gaussian_samples(5, -1.0, seed=13)
    alone = Calibration.fit(text, garbage, spec, fit_weights=False)
    shrunk = Calibration.fit(
        text, garbage, spec, fit_weights=False, prior=prior, prior_strength=200
    )
    for x in (-2.0, 2.0):
        target = prior.apply({'a': x})['a']
        assert abs(shrunk.apply({'a': x})['a'] - target) < 0.2 * abs(target)
        assert abs(alone.apply({'a': x})['a'] - target) > 0.3 * abs(target)


def test_plentiful_fit_overrides_prior():
    spec = {'a': BinSpec(-4, 4, 0.5)}
    prior = Calibration.fit(
        _gaussian_samples(20000, 1.0, seed=14),
        _gaussian_samples(20000, -1.0, seed=15),
        spec,
        fit_weights=False,
    )
    # The opposite direction, with plenty of data
    text = _gaussian_samples(20000, -1.0, seed=16)
    garbage = _gaussian_samples(20000, 1.0, seed=17)
    fit = Calibration.fit(
        text, garbage, spec, fit_weights=False, prior=prior, prior_strength=200
    )
    assert fit.apply({'a': 1.5})['a'] < -1.0
