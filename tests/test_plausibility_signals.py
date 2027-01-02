# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for the per-token signals of text plausibility."""

from __future__ import annotations

import logging
import os

import pytest

from ocrmypdf._plausibility._ngram import Lexicon, NgramModel, letter_runs
from ocrmypdf._plausibility._signals import (
    Token,
    confidence,
    geometry,
    hygiene,
    script_of,
    shape,
    tokenize,
)

from .conftest import needs_word_lists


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


class TestScriptOf:
    @pytest.mark.parametrize(
        ('char', 'script'),
        [
            ('a', 'LATIN'),
            ('\u00aa', 'LATIN'),  # feminine ordinal indicator
            ('\u00ba', 'LATIN'),  # masculine ordinal indicator
            ('\u212b', 'LATIN'),  # angstrom sign
            ('\U0001d400', 'LATIN'),  # mathematical bold capital A
            ('\u2126', 'GREEK'),  # ohm sign
            ('\u2135', 'HEBREW'),  # alef symbol
            ('\u30fc', 'CJK'),  # prolonged sound mark
        ],
    )
    def test_letters_standing_for_another_letter(self, char, script):
        assert script_of(char) == script

    @pytest.mark.parametrize('char', ['1', '-', '\u00b5', '\u02b0'])
    def test_no_script(self, char):
        assert script_of(char) is None  # digits, punctuation, micro sign, modifier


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
        'word',
        [
            'µm',  # micro sign, Script=Common in Unicode
            'µg',
            'Nº',  # masculine ordinal indicator, Script=Latin
            'nª',
            '\u2135\u2136',  # alef and bet symbols, Script=Hebrew
            '\U0001d465y',  # mathematical italic small x with a plain letter
        ],
    )
    def test_sign_letters_are_not_a_script_mix(self, word):
        assert shape(Token(word)) > 0

    @pytest.mark.parametrize(
        'word',
        [
            'हिन्दी',  # Devanagari vowel signs and virama
            'ครับ',  # Thai vowel above its consonant
            'العَرَبِيَّة',  # Arabic with the vowels written out
            'שָׁלוֹם',  # Hebrew with points
            'cafe\u0301s',  # decomposed accent
            'می\u200cخواهم',  # Persian with a zero width non-joiner
        ],
    )
    def test_marks_and_joiners_inside_a_word_are_ordinary(self, word):
        assert shape(Token(word)) > 0

    def test_mark_without_a_letter_is_negative(self):
        assert shape(Token('\u0301word')) < 0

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

    @pytest.mark.parametrize(
        ('word', 'runs'),
        [
            ('हिन्दी', ['हिन्दी']),
            ('ครับ', ['ครับ']),
            ('İstanbul', ['i\u0307stanbul']),  # lowercase İ is i and a combining dot
            ("l'été", ['l', 'été']),
        ],
    )
    def test_marks_stay_with_their_letters(self, word, runs):
        assert letter_runs(word) == runs

    def test_roundtrip(self, model, tmp_path):
        path = tmp_path / 'model.json.gz'
        model.save(path)
        loaded = NgramModel.load(path)
        assert loaded.llr('thinking') == pytest.approx(model.llr('thinking'))


class TestLexicon:
    @pytest.mark.parametrize(
        ('listed', 'read'),
        [
            ("l'été", 'l’été'),
            ('aujourd’hui', "aujourd'hui"),
            ("don't", 'Don’t'),
        ],
    )
    def test_either_apostrophe_matches(self, listed, read):
        assert read in Lexicon([listed])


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
        tessdata = tmp_path / 'tessdata'
        tessdata.mkdir()
        (tessdata / 'xyz.traineddata').write_bytes(b'traineddata')
        monkeypatch.setattr(_ngram, 'tessdata_dir', lambda: tessdata)
        monkeypatch.setattr(_ngram, 'extract_wordlist', lambda lang: self.WORDS)
        _ngram.load_language.cache_clear()
        yield user, temp
        _ngram.load_language.cache_clear()

    @staticmethod
    def _files(path):
        return sorted(p.name for p in path.rglob('*') if p.is_file())

    @classmethod
    def _kinds(cls, path):
        """The cached files of language xyz, without their source stamp."""
        names = cls._files(path)
        assert all(n.startswith('xyz.') for n in names), names
        return sorted(n.split('.', 2)[2] for n in names)

    def test_builds_and_caches(self, dirs, caplog):
        from ocrmypdf._plausibility import _ngram

        user, temp = dirs
        with caplog.at_level(logging.INFO, logger=_ngram.log.name):
            _model, lexicon = _ngram.load_language('xyz')
        assert 'garden' in lexicon
        assert self._kinds(user) == ['ngram.json.gz', 'words.txt.gz']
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
        assert self._kinds(temp) == ['ngram.json.gz', 'words.txt.gz']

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

    def test_changed_tessdata_builds_again(self, dirs, monkeypatch, caplog):
        from ocrmypdf._plausibility import _ngram

        user, _temp = dirs
        _ngram.load_language('xyz')
        before = self._files(user)
        _ngram.load_language.cache_clear()

        traineddata = _ngram.tessdata_dir() / 'xyz.traineddata'
        traineddata.write_bytes(b'newer traineddata')  # as a package update would
        monkeypatch.setattr(_ngram, 'extract_wordlist', lambda lang: ['meadow'])
        with caplog.at_level(logging.INFO, logger=_ngram.log.name):
            _model, lexicon = _ngram.load_language('xyz')
        assert 'meadow' in lexicon
        assert "Building" in caplog.records[0].getMessage()
        after = self._files(user)
        assert len(after) == 2
        assert not set(before) & set(after)  # the stale model was removed

    def test_unstamped_model_is_replaced(self, dirs):
        from ocrmypdf._plausibility import _ngram

        user, _temp = dirs
        user.mkdir(parents=True)
        (user / 'xyz.ngram.json.gz').write_bytes(b'old')
        (user / 'xyz.words.txt.gz').write_bytes(b'old')
        _model, lexicon = _ngram.load_language('xyz')
        assert 'garden' in lexicon
        assert self._kinds(user) == ['ngram.json.gz', 'words.txt.gz']
        assert 'xyz.ngram.json.gz' not in self._files(user)

    def test_build_languages(self, dirs, monkeypatch, capsys):
        from ocrmypdf._plausibility import _ngram

        user, _temp = dirs
        tessdata = _ngram.tessdata_dir()
        (tessdata / 'osd.traineddata').write_bytes(b'osd')

        def wordlist(lang):
            if lang == 'osd':
                raise FileNotFoundError("osd.traineddata has no word list")
            return self.WORDS

        monkeypatch.setattr(_ngram, 'extract_wordlist', wordlist)
        monkeypatch.setattr(_ngram, '_installed_languages', lambda: {'xyz', 'osd'})
        assert _ngram.build_languages() == ['xyz']
        assert self._kinds(user) == ['ngram.json.gz', 'words.txt.gz']

    def test_quality_build_command(self, dirs, monkeypatch, capsys):
        from ocrmypdf import quality

        user, _temp = dirs
        assert quality.main(['build', 'xyz']) == 0
        assert self._kinds(user) == ['ngram.json.gz', 'words.txt.gz']
        assert 'xyz' in capsys.readouterr().out

    def test_quality_build_command_fails_on_missing_language(self, dirs, capsys):
        from ocrmypdf import quality

        assert quality.main(['build', 'nosuchlang']) == 1
        assert 'nosuchlang' in capsys.readouterr().err

    def test_build_languages_skips_unreadable_word_list(self, dirs, monkeypatch):
        import subprocess

        from ocrmypdf._plausibility import _ngram

        user, _temp = dirs
        (_ngram.tessdata_dir() / 'bad.traineddata').write_bytes(b'bad')

        def wordlist(lang):
            if lang == 'bad':
                raise subprocess.CalledProcessError(1, ['dawg2wordlist'])
            return self.WORDS

        monkeypatch.setattr(_ngram, 'extract_wordlist', wordlist)
        monkeypatch.setattr(_ngram, '_installed_languages', lambda: {'xyz', 'bad'})
        assert _ngram.build_languages() == ['xyz']

    def test_quality_build_command_reports_unreadable_word_list(
        self, dirs, monkeypatch, capsys
    ):
        import subprocess

        from ocrmypdf import quality
        from ocrmypdf._plausibility import _ngram

        def wordlist(lang):
            raise subprocess.CalledProcessError(1, ['dawg2wordlist'])

        monkeypatch.setattr(_ngram, 'extract_wordlist', wordlist)
        assert quality.main(['build', 'xyz']) == 1
        assert 'xyz' in capsys.readouterr().err


@needs_word_lists
def test_word_list_from_legacy_components(tmp_path):
    """Language data with only the legacy engine's word list can be read.

    Data from tesseract-ocr/tessdata, as Alpine packages for some languages,
    has no separate LSTM unicharset.
    """
    from ocrmypdf._plausibility import _ngram

    lstm_words = _ngram.extract_wordlist('eng')
    unpacked = tmp_path / 'unpacked'
    unpacked.mkdir()
    traineddata = _ngram.tessdata_dir() / 'eng.traineddata'
    _ngram._run(
        ['combine_tessdata', '-u', os.fspath(traineddata), os.fspath(unpacked / 'eng.')]
    )
    # Keep the word list and its unicharset only as the legacy components
    parts = tmp_path / 'parts'
    parts.mkdir()
    for src, dst in [
        ('lstm', 'lstm'),
        ('version', 'version'),
        ('lstm-unicharset', 'unicharset'),
        ('lstm-word-dawg', 'word-dawg'),
    ]:
        (parts / f'eng.{dst}').write_bytes((unpacked / f'eng.{src}').read_bytes())
    _ngram._run(['combine_tessdata', os.fspath(parts / 'eng.')])
    tessdata = tmp_path / 'tessdata'
    tessdata.mkdir()
    (parts / 'eng.traineddata').rename(tessdata / 'eng.traineddata')

    assert _ngram.extract_wordlist('eng', tessdata) == lstm_words


class TestTessdataDir:
    """Where the language data is, as Tesseract 5 and 4 report it."""

    def test_from_list_langs(self, monkeypatch, tmp_path):
        from ocrmypdf._plausibility import _ngram

        out = f'List of available languages in "{tmp_path}/" (1):\neng\n'
        monkeypatch.setattr(_ngram, '_list_langs_output', lambda: out)
        assert _ngram.tessdata_dir() == tmp_path

    def test_tesseract_4_uses_tessdata_prefix(self, monkeypatch, tmp_path):
        from ocrmypdf._plausibility import _ngram

        (tmp_path / 'eng.traineddata').write_bytes(b'')
        out = 'List of available languages (1):\neng\n'
        monkeypatch.setattr(_ngram, '_list_langs_output', lambda: out)
        monkeypatch.setenv('TESSDATA_PREFIX', str(tmp_path))
        assert _ngram.tessdata_dir() == tmp_path

    def test_tesseract_4_searches_usual_places(self, monkeypatch, tmp_path):
        from ocrmypdf._plausibility import _ngram

        empty = tmp_path / 'empty'
        empty.mkdir()
        found = tmp_path / 'share' / 'tesseract-ocr' / '4.00' / 'tessdata'
        found.mkdir(parents=True)
        (found / 'eng.traineddata').write_bytes(b'')
        out = 'List of available languages (1):\neng\n'
        monkeypatch.setattr(_ngram, '_list_langs_output', lambda: out)
        monkeypatch.delenv('TESSDATA_PREFIX', raising=False)
        monkeypatch.setattr(
            _ngram,
            '_USUAL_TESSDATA',
            (str(empty), str(tmp_path / 'share' / 'tesseract-ocr' / '*' / 'tessdata')),
        )
        assert _ngram.tessdata_dir() == found

    def test_not_found(self, monkeypatch, tmp_path):
        from ocrmypdf._plausibility import _ngram

        monkeypatch.setattr(
            _ngram, '_list_langs_output', lambda: 'List of available languages (0):\n'
        )
        monkeypatch.delenv('TESSDATA_PREFIX', raising=False)
        monkeypatch.setattr(_ngram, '_USUAL_TESSDATA', (str(tmp_path),))
        with pytest.raises(FileNotFoundError):
            _ngram.tessdata_dir()
