# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for the per-token signals of text plausibility."""

from __future__ import annotations

import logging
import os

import pytest

from ocrmypdf._plausibility._ngram import NgramModel
from ocrmypdf._plausibility._signals import (
    Token,
    confidence,
    geometry,
    hygiene,
    shape,
    tokenize,
)


class TestHygiene:
    @pytest.mark.parametrize('word', ['hello', 'Größe', 'naïve', 'данные', '数据'])
    def test_clean_text_is_mildly_positive(self, word):
        assert 0 < hygiene(Token(word)) < 0.5

    @pytest.mark.parametrize(
        'word',
        [
            'hel\ufffdlo',  # replacement character
            '',  # private use area
            'ab\x07c',  # control character
            'cafÃ©',  # UTF-8 read as cp1252
            'donâ€™t',
        ],
    )
    def test_damage_is_strongly_negative(self, word):
        assert hygiene(Token(word)) <= -2.5

    def test_joiners_are_allowed(self):
        assert hygiene(Token('क्‍ष')) > 0  # zero width joiner in Devanagari


class TestShape:
    @pytest.mark.parametrize(
        'word',
        ['Hello', 'hello,', 'HELLO', '"quoted"', "don't", 'McDonald', 'e-mail'],
    )
    def test_ordinary_words_are_positive(self, word):
        assert shape(Token(word)) > 0

    @pytest.mark.parametrize(
        'word',
        [
            'コンピューター',  # katakana with the prolonged sound mark
            'データ',
            'らーめん',  # the mark is shared with hiragana
            'ﾃﾞｰﾀ',  # halfwidth katakana
        ],
    )
    def test_prolonged_sound_mark_is_not_a_script_mix(self, word):
        assert shape(Token(word)) > 0

    @pytest.mark.parametrize(
        'number',
        [
            '1,234.56',
            '1.234,56',
            '2024-03-15',
            '15/03/2024',
            '$12.50',
            '€1 200',
            '15%',
            '(42)',
            '12:30',
            '3rd',
            '1er',
            '10kg',
            '+1-555-123-4567',
            '1.2.3',
            '-0.5',
            '4.4e+12',
            '1.5E-3',
        ],
    )
    def test_numbers_are_plausible(self, number):
        assert shape(Token(number)) >= 1.0

    @pytest.mark.parametrize('bare', ['2', '25', '007'])
    def test_structured_numbers_beat_bare_digits(self, bare):
        assert shape(Token('$64,388.23')) > shape(Token(bare))
        assert shape(Token('2024-03-15')) > shape(Token(bare))

    @pytest.mark.parametrize('code', ['A4', 'B12', 'ISO9001', 'INV-2024-0042'])
    def test_codes_are_not_penalized(self, code):
        assert shape(Token(code)) >= 0

    @pytest.mark.parametrize(
        'word',
        [
            'l0ve',  # digit inside a lowercase word
            'wh1te',
            'HeLlOwO',  # repeated case flips
            'Hеllo',  # Cyrillic е among Latin
            'ab|cd',  # pipe inside a word
            'heeeeelp',  # long repeat
            '|',
            '~^',
        ],
    )
    def test_garble_shapes_are_negative(self, word):
        assert shape(Token(word)) < 0

    @pytest.mark.parametrize('punct', ['-', '—', '&', '•', '§', '.....'])
    def test_ordinary_punctuation_is_neutral(self, punct):
        assert shape(Token(punct)) >= 0


class TestConfidence:
    def test_absent_confidence_abstains(self):
        assert confidence(Token('word')) is None

    def test_high_confidence_is_positive(self):
        assert confidence(Token('word', confidence=0.96)) > 0

    def test_low_confidence_is_negative(self):
        assert confidence(Token('word', confidence=0.3)) < 0

    def test_monotonic(self):
        values = [confidence(Token('w', confidence=c / 10)) for c in range(11)]
        assert values == sorted(values)


class TestGeometry:
    def test_absent_geometry_abstains(self):
        assert geometry(Token('word')) is None

    def test_ordinary_word_box(self):
        assert geometry(Token('word', width=80, height=40, line_height=40)) > 0

    def test_tiny_box_on_tall_line_is_negative(self):
        assert geometry(Token('word', width=6, height=4, line_height=40)) < 0


class TestTokenize:
    def test_splits_on_whitespace(self):
        assert [t.text for t in tokenize('the quick  brown')] == [
            'the',
            'quick',
            'brown',
        ]

    def test_merges_adjacent_cjk_tokens(self):
        tokens = [Token('数'), Token('据'), Token('abc'), Token('分'), Token('析')]
        assert [t.text for t in tokenize(tokens)] == ['数据', 'abc', '分析']

    def test_merges_cjk_tokens_with_prolonged_sound_mark(self):
        tokens = [Token('東京'), Token('の'), Token('スーパー'), Token('abc')]
        assert [t.text for t in tokenize(tokens)] == ['東京のスーパー', 'abc']

    def test_merged_cjk_tokens_combine_measurements(self):
        tokens = [
            Token('数', confidence=0.9, width=10, height=10, line_height=12),
            Token('据', confidence=0.5, width=12, height=11, line_height=12),
        ]
        (merged,) = tokenize(tokens)
        assert merged.confidence == pytest.approx(0.7)
        assert merged.width == 22
        assert merged.height == 11


@pytest.fixture(scope='module')
def model():
    words = [
        'the',
        'quick',
        'brown',
        'fox',
        'jumps',
        'over',
        'lazy',
        'dog',
        'and',
        'then',
        'there',
        'was',
        'another',
        'other',
        'mother',
        'brother',
        'weather',
        'together',
        'nothing',
        'something',
        'thinking',
        'running',
        'jumping',
        'quickly',
        'slowly',
        'brown',
        'crown',
        'frown',
        'down',
        'town',
    ]
    return NgramModel.from_words(words * 5)


class TestNgram:
    def test_word_like_text_beats_garble(self, model):
        assert model.llr('thinking') > 0
        assert model.llr('thinking') > model.llr('gnikniht')
        assert model.llr('xqzvkj') < 0

    def test_substitution_cipher_is_negative(self, model):
        assert model.llr('uifsf') < model.llr('there')

    def test_unknown_script_abstains(self, model):
        assert model.llr('данные') is None

    def test_no_letters_abstains(self, model):
        assert model.llr('1234') is None

    def test_case_insensitive(self, model):
        assert model.llr('THERE') == pytest.approx(model.llr('there'))

    def test_roundtrip(self, model, tmp_path):
        path = tmp_path / 'model.json.gz'
        model.save(path)
        loaded = NgramModel.load(path)
        assert loaded.llr('thinking') == pytest.approx(model.llr('thinking'))


class TestLanguageCache:
    WORDS = ['house', 'garden', 'window', 'river']

    @pytest.fixture
    def dirs(self, tmp_path, monkeypatch):
        """The user's cache and the system's temporary directory, for tests."""
        import tempfile

        from ocrmypdf._plausibility import _ngram

        user = tmp_path / 'user' / 'ocrmypdf' / 'plausibility'
        temp = tmp_path / 'temp'
        temp.mkdir()
        monkeypatch.setattr(_ngram, '_user_cache', lambda: user)
        monkeypatch.setattr(tempfile, 'tempdir', str(temp))
        monkeypatch.setattr(_ngram, 'extract_wordlist', lambda lang: self.WORDS)
        _ngram.load_language.cache_clear()
        yield user, temp
        _ngram.load_language.cache_clear()

    @staticmethod
    def _files(path):
        return sorted(p.name for p in path.rglob('*') if p.is_file())

    def test_builds_and_caches(self, dirs, caplog):
        from ocrmypdf._plausibility import _ngram

        user, temp = dirs
        with caplog.at_level(logging.INFO, logger=_ngram.log.name):
            _model, lexicon = _ngram.load_language('xyz')
        assert 'garden' in lexicon
        assert self._files(user) == ['xyz.ngram.json.gz', 'xyz.words.txt.gz']
        assert not self._files(temp)
        assert [r.getMessage() for r in caplog.records] == [
            "Building OCR plausibility model for language xyz"
        ]

    def test_cached_model_is_not_built_again(self, dirs, monkeypatch, caplog):
        from ocrmypdf._plausibility import _ngram

        _ngram.load_language('xyz')
        _ngram.load_language.cache_clear()

        def no_build(lang):
            raise AssertionError("built again")

        monkeypatch.setattr(_ngram, 'extract_wordlist', no_build)
        with caplog.at_level(logging.INFO, logger=_ngram.log.name):
            _model, lexicon = _ngram.load_language('xyz')
        assert 'river' in lexicon
        assert not caplog.records

    def test_unwritable_user_cache_falls_back_to_temp(self, dirs, monkeypatch):
        from ocrmypdf._plausibility import _ngram

        user, temp = dirs
        user.parent.parent.mkdir(parents=True)
        user.parent.write_text('not a directory')  # unwritable even for root
        _ngram.load_language('xyz')
        assert self._files(temp) == ['xyz.ngram.json.gz', 'xyz.words.txt.gz']

        _ngram.load_language.cache_clear()
        monkeypatch.setattr(_ngram, 'extract_wordlist', None)  # must not build
        _model, lexicon = _ngram.load_language('xyz')
        assert 'window' in lexicon

    @pytest.mark.skipif(not hasattr(os, 'getuid'), reason="POSIX ownership")
    def test_temp_cache_shared_with_others_is_not_used(self, dirs):
        from ocrmypdf._plausibility import _ngram

        user, temp = dirs
        user.parent.parent.mkdir(parents=True)
        user.parent.write_text('not a directory')
        private = _ngram._temp_cache().parent
        private.mkdir()
        private.chmod(0o777)
        _ngram.load_language('xyz')
        assert not self._files(temp)

    def test_nowhere_to_save_still_gives_a_model(self, dirs, monkeypatch, caplog):
        from ocrmypdf._plausibility import _ngram

        def save_partly(self, path):
            path.write_bytes(b'\x1f\x8b')
            raise OSError("disk full")

        user, temp = dirs
        monkeypatch.setattr(_ngram.NgramModel, 'save', save_partly)
        with caplog.at_level(logging.INFO, logger=_ngram.log.name):
            _model, lexicon = _ngram.load_language('xyz')
        assert 'house' in lexicon
        assert not self._files(user)
        assert not self._files(temp)
        assert "will be built again" in caplog.records[-1].getMessage()
