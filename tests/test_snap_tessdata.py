# SPDX-FileCopyrightText: 2027 Technetiumly
# SPDX-License-Identifier: MPL-2.0

"""Tests for on-demand Tesseract language packs in read-only packagings."""

from __future__ import annotations

import hashlib
import io
import sys
import urllib.error
from types import SimpleNamespace

import pytest

from ocrmypdf import _snap_tessdata
from ocrmypdf.builtin_plugins import tesseract_ocr
from ocrmypdf.exceptions import MissingDependencyError

FAKE_CONTENT = b'pretend this is a traineddata file'


def _git_blob_sha1(content: bytes) -> str:
    return hashlib.sha1(f'blob {len(content)}\0'.encode() + content).hexdigest()


@pytest.fixture(autouse=True)
def clear_language_env(monkeypatch):
    """Keep host snap and tessdata settings out of these tests."""
    monkeypatch.delenv(_snap_tessdata.DOWNLOAD_LANGUAGES_ENV, raising=False)
    monkeypatch.delenv(_snap_tessdata.BUNDLED_TESSDATA_ENV, raising=False)
    monkeypatch.delenv('TESSDATA_PREFIX', raising=False)


@pytest.fixture
def symlink_supported(tmp_path):
    probe = tmp_path / 'symlink-probe'
    try:
        probe.symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError) as e:
        pytest.skip(f'cannot create symlinks on this system: {e}')
    return True


@pytest.fixture
def fake_language(monkeypatch):
    """Add a language to the catalog with known content."""
    monkeypatch.setitem(
        _snap_tessdata.TRAINEDDATA,
        'xyz',
        (len(FAKE_CONTENT), _git_blob_sha1(FAKE_CONTENT)),
    )
    return FAKE_CONTENT


@pytest.fixture
def bundle(tmp_path):
    """A stand-in for the read-only tessdata staged in the snap."""
    bundled = tmp_path / 'snap' / 'usr' / 'share' / 'tessdata'
    (bundled / 'configs').mkdir(parents=True)
    (bundled / 'configs' / 'pdf').write_text('tessedit_create_pdf 1')
    (bundled / 'eng.traineddata').write_bytes(b'bundled english')
    (bundled / 'osd.traineddata').write_bytes(b'bundled osd')
    return bundled


class _Response:
    def __init__(self, content: bytes):
        self.stream = io.BytesIO(content)

    def read(self, n=-1):
        return self.stream.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestLinkBundledData:
    def test_links_bundled_data(self, bundle, tmp_path, symlink_supported):
        tessdata = tmp_path / 'common' / 'tessdata'
        _snap_tessdata.link_bundled_data(bundle, tessdata)

        assert tessdata.is_dir()
        assert (tessdata / 'configs').is_symlink()
        assert (tessdata / 'eng.traineddata').is_symlink()
        assert (tessdata / 'configs' / 'pdf').read_text() == 'tessedit_create_pdf 1'
        assert (tessdata / 'eng.traineddata').read_bytes() == b'bundled english'
        assert {p.name for p in tessdata.iterdir()} == {
            'configs',
            'eng.traineddata',
            'osd.traineddata',
        }

    def test_is_idempotent(self, bundle, tmp_path, symlink_supported):
        tessdata = tmp_path / 'tessdata'
        _snap_tessdata.link_bundled_data(bundle, tessdata)
        links = {p.name: p.readlink() for p in tessdata.iterdir()}
        _snap_tessdata.link_bundled_data(bundle, tessdata)
        assert {p.name: p.readlink() for p in tessdata.iterdir()} == links

    def test_keeps_user_files(self, bundle, tmp_path, symlink_supported):
        tessdata = tmp_path / 'tessdata'
        tessdata.mkdir()
        custom = tessdata / 'eng.traineddata'
        custom.write_bytes(b'user supplied english')
        _snap_tessdata.link_bundled_data(bundle, tessdata)
        assert not custom.is_symlink()
        assert custom.read_bytes() == b'user supplied english'
        assert (tessdata / 'osd.traineddata').is_symlink()

    def test_updates_links_from_old_revision(self, bundle, tmp_path, symlink_supported):
        old_bundle = tmp_path / 'snap' / 'oldrev' / 'usr' / 'share' / 'tessdata'
        old_bundle.mkdir(parents=True)
        (old_bundle / 'eng.traineddata').write_bytes(b'old english')
        tessdata = tmp_path / 'tessdata'
        tessdata.mkdir()
        (tessdata / 'eng.traineddata').symlink_to(old_bundle / 'eng.traineddata')

        _snap_tessdata.link_bundled_data(bundle, tessdata)
        assert (tessdata / 'eng.traineddata').read_bytes() == b'bundled english'
        assert (tessdata / 'eng.traineddata').readlink() == (
            bundle.resolve() / 'eng.traineddata'
        )

    def test_keeps_user_symlinks(self, bundle, tmp_path, symlink_supported):
        tessdata = tmp_path / 'tessdata'
        tessdata.mkdir()
        custom = tmp_path / 'my-eng.traineddata'
        custom.write_bytes(b'custom english')
        link = tessdata / 'eng.traineddata'
        link.symlink_to(custom)

        _snap_tessdata.link_bundled_data(bundle, tessdata)
        assert link.readlink() == custom
        assert link.read_bytes() == b'custom english'
        assert (tessdata / 'osd.traineddata').is_symlink()

    def test_missing_bundle_raises(self, tmp_path):
        with pytest.raises(MissingDependencyError, match='was not found'):
            _snap_tessdata.link_bundled_data(
                tmp_path / 'no-such-bundle', tmp_path / 'tessdata'
            )


class TestDownloadLanguage:
    def test_downloads_and_verifies(self, fake_language, tmp_path, monkeypatch):
        calls = []

        def urlopen(url, timeout):
            calls.append((url, timeout))
            return _Response(FAKE_CONTENT)

        monkeypatch.setattr(_snap_tessdata, '_urlopen', urlopen)
        tessdata = tmp_path / 'tessdata'
        path = _snap_tessdata.download_language('xyz', tessdata)

        assert path == tessdata / 'xyz.traineddata'
        assert path.read_bytes() == FAKE_CONTENT
        assert calls == [
            (
                'https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/'
                '4.1.0/xyz.traineddata',
                _snap_tessdata.DOWNLOAD_TIMEOUT,
            )
        ]
        # A second request finds the downloaded file without downloading again
        assert _snap_tessdata.download_language('xyz', tessdata) == path
        assert len(calls) == 1
        assert list(tessdata.iterdir()) == [path]  # no temporary files left

    @pytest.mark.skipif(sys.platform == 'win32', reason='POSIX permissions')
    def test_readable_by_other_users(self, fake_language, tmp_path, monkeypatch):
        monkeypatch.setattr(
            _snap_tessdata,
            '_urlopen',
            lambda url, timeout: _Response(FAKE_CONTENT),
        )
        path = _snap_tessdata.download_language('xyz', tmp_path)
        assert path.stat().st_mode & 0o044 == 0o044

    def test_rejects_checksum_mismatch(self, fake_language, tmp_path, monkeypatch):
        monkeypatch.setattr(
            _snap_tessdata,
            '_urlopen',
            lambda url, timeout: _Response(b'corrupted traineddata'),
        )
        tessdata = tmp_path / 'tessdata'
        with pytest.raises(MissingDependencyError, match='does not match'):
            _snap_tessdata.download_language('xyz', tessdata)
        assert list(tessdata.iterdir()) == []

    def test_rejects_oversized_download(self, fake_language, tmp_path, monkeypatch):
        monkeypatch.setattr(
            _snap_tessdata,
            '_urlopen',
            lambda url, timeout: _Response(FAKE_CONTENT + b'trailing junk'),
        )
        tessdata = tmp_path / 'tessdata'
        with pytest.raises(MissingDependencyError, match='does not match'):
            _snap_tessdata.download_language('xyz', tessdata)
        assert list(tessdata.iterdir()) == []

    def test_network_error_is_explained(self, fake_language, tmp_path, monkeypatch):
        def failing_urlopen(url, timeout):
            raise urllib.error.URLError('network unreachable')

        monkeypatch.setattr(_snap_tessdata, '_urlopen', failing_urlopen)
        tessdata = tmp_path / 'tessdata'
        with pytest.raises(MissingDependencyError) as excinfo:
            _snap_tessdata.download_language('xyz', tessdata)
        message = str(excinfo.value)
        assert "language data for 'xyz'" in message
        assert 'xyz.traineddata' in message
        assert 'internet connection' in message
        assert list(tessdata.iterdir()) == []

    def test_unknown_language_is_explained(self, tmp_path):
        tessdata = tmp_path / 'tessdata'
        with pytest.raises(MissingDependencyError) as excinfo:
            _snap_tessdata.download_language('klz', tessdata)
        message = str(excinfo.value)
        assert "'klz' is not available" in message
        assert str(tessdata) in message
        assert 'custom klz.traineddata' in message
        assert not tessdata.exists()

    @pytest.mark.parametrize('lang', ['../evil', 'a/b', '..', '.hidden', 'a\\b'])
    def test_rejects_unsafe_names(self, tmp_path, lang):
        tessdata = tmp_path / 'tessdata'
        with pytest.raises(MissingDependencyError, match='is not available'):
            _snap_tessdata.download_language(lang, tessdata)
        assert not (tmp_path / 'evil.traineddata').exists()

    def test_uses_cached_file_without_network(self, tmp_path, monkeypatch):
        tessdata = tmp_path / 'tessdata'
        tessdata.mkdir()
        existing = tessdata / 'xyz.traineddata'
        existing.write_bytes(b'already here')

        def fail(*args):
            raise AssertionError('should not download')

        monkeypatch.setattr(_snap_tessdata, '_urlopen', fail)
        assert _snap_tessdata.download_language('xyz', tessdata) == existing


class TestEnsureLanguages:
    def test_disabled_by_default(self, tmp_path, monkeypatch):
        tessdata = tmp_path / 'tessdata'
        monkeypatch.setenv('TESSDATA_PREFIX', str(tessdata))

        def fail(*args):
            raise AssertionError('should not download')

        monkeypatch.setattr(_snap_tessdata, '_urlopen', fail)
        _snap_tessdata.ensure_languages(['deu'])
        assert not tessdata.exists()

    def test_links_bundle_and_downloads_missing(
        self, bundle, fake_language, tmp_path, monkeypatch, symlink_supported
    ):
        tessdata = tmp_path / 'common' / 'tessdata'
        monkeypatch.setenv(_snap_tessdata.DOWNLOAD_LANGUAGES_ENV, '1')
        monkeypatch.setenv(_snap_tessdata.BUNDLED_TESSDATA_ENV, str(bundle))
        monkeypatch.setenv('TESSDATA_PREFIX', str(tessdata))
        calls = []

        def urlopen(url, timeout):
            calls.append(url)
            return _Response(FAKE_CONTENT)

        monkeypatch.setattr(_snap_tessdata, '_urlopen', urlopen)
        _snap_tessdata.ensure_languages(['eng', 'xyz', 'xyz'])

        assert (tessdata / 'eng.traineddata').is_symlink()
        assert (tessdata / 'configs').is_symlink()
        assert (tessdata / 'xyz.traineddata').read_bytes() == FAKE_CONTENT
        assert len(calls) == 1

    def test_skips_languages_already_present(
        self, fake_language, tmp_path, monkeypatch
    ):
        tessdata = tmp_path / 'tessdata'
        tessdata.mkdir()
        (tessdata / 'xyz.traineddata').write_bytes(b'already here')
        monkeypatch.setenv(_snap_tessdata.DOWNLOAD_LANGUAGES_ENV, '1')
        monkeypatch.setenv('TESSDATA_PREFIX', str(tessdata))

        def fail(*args):
            raise AssertionError('should not download')

        monkeypatch.setattr(_snap_tessdata, '_urlopen', fail)
        _snap_tessdata.ensure_languages(['xyz'])

    def test_skips_reserved_languages(self, tmp_path, monkeypatch):
        tessdata = tmp_path / 'tessdata'
        monkeypatch.setenv(_snap_tessdata.DOWNLOAD_LANGUAGES_ENV, '1')
        monkeypatch.setenv('TESSDATA_PREFIX', str(tessdata))

        def fail(*args):
            raise AssertionError('should not download')

        monkeypatch.setattr(_snap_tessdata, '_urlopen', fail)
        _snap_tessdata.ensure_languages(['osd', 'equ'])
        assert list(tessdata.iterdir()) == []

    def test_without_tessdata_prefix_warns(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv(_snap_tessdata.DOWNLOAD_LANGUAGES_ENV, '1')
        monkeypatch.setenv(
            _snap_tessdata.BUNDLED_TESSDATA_ENV, str(tmp_path / 'missing')
        )
        _snap_tessdata.ensure_languages(['fra'])
        assert 'TESSDATA_PREFIX is not' in caplog.text

    def test_unknown_language_raises(self, tmp_path, monkeypatch):
        tessdata = tmp_path / 'tessdata'
        monkeypatch.setenv(_snap_tessdata.DOWNLOAD_LANGUAGES_ENV, '1')
        monkeypatch.setenv('TESSDATA_PREFIX', str(tessdata))
        with pytest.raises(MissingDependencyError, match="'klz' is not available"):
            _snap_tessdata.ensure_languages(['klz'])


class TestTesseractPluginHook:
    def _options(self, languages):
        return SimpleNamespace(
            ocr_engine='tesseract',
            languages=languages,
            tesseract=SimpleNamespace(thresholding=0),
        )

    def test_check_options_prepares_languages(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            _snap_tessdata,
            'ensure_languages',
            lambda languages: calls.append(list(languages)),
        )
        monkeypatch.setattr(tesseract_ocr, 'check_external_program', lambda **kw: None)
        monkeypatch.setattr(
            tesseract_ocr.tesseract,
            'version',
            lambda: tesseract_ocr.tesseract.TesseractVersion('5.5.0'),
        )
        tesseract_ocr.check_options(self._options(['eng', 'deu']))
        assert calls == [['eng', 'deu']]

    @pytest.mark.parametrize('engine', ['rapidocr', 'none'])
    def test_check_options_skips_other_engines(self, monkeypatch, engine):
        calls = []
        monkeypatch.setattr(
            _snap_tessdata,
            'ensure_languages',
            lambda languages: calls.append(list(languages)),
        )
        options = self._options(['deu'])
        options.ocr_engine = engine
        tesseract_ocr.check_options(options)
        assert calls == []


def test_catalog_matches_tessdata_fast_4_1_0():
    # Ubuntu 26.04's tesseract-ocr-eng and tesseract-ocr-osd packages ship
    # these exact files, so the snap's bundled data and downloaded data agree.
    assert _snap_tessdata.TRAINEDDATA['eng'] == (
        4113088,
        'bbef4675053b5b468cdb477053e28b1c698ba08e',
    )
    assert _snap_tessdata.TRAINEDDATA['osd'] == (
        10562727,
        '527457ca8f8fe1fda7c2f88bce3c0e4be12be9d0',
    )
    assert 'fra' in _snap_tessdata.TRAINEDDATA
    assert 'chi_sim' in _snap_tessdata.TRAINEDDATA
    assert all('/' not in lang for lang in _snap_tessdata.TRAINEDDATA)
