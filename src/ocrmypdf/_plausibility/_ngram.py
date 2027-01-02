# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Character n-gram models of words, trained from Tesseract's own wordlists.

A model scores a word by how much better a character trigram model predicts
it than a unigram model of the same language does. The unigram baseline
already knows which letters the language uses and how often, so what remains
is evidence of sequence: whether the letters come in an order the language
produces. That separates words from random strings and from text whose
characters were consistently remapped (a broken ToUnicode map), whose letter
frequencies look plausible but whose order does not.

Every installed ``.traineddata`` file carries a word list for its language.
:func:`load_language` extracts it with Tesseract's ``combine_tessdata`` and
``dawg2wordlist`` tools, and caches the trained model. The cached files are
stamped with the size and time of the ``.traineddata`` file they came from,
so a model is built again when the language data is updated.
"""

from __future__ import annotations

import contextlib
import getpass
import gzip
import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unicodedata
from collections import Counter
from collections.abc import Iterable
from functools import cache
from pathlib import Path

log = logging.getLogger(__name__)

_BOS = '\x02'
_EOS = '\x03'
_LAMBDAS = (0.6, 0.3, 0.1)  # trigram, bigram, unigram interpolation
_MIN_COVERAGE = 0.6  # share of letters the model must know to judge a word
_LETTER_RUN = re.compile(r'[^\W\d_]+')
# Word lists and text write the apostrophe either way: l'été, l’été
_APOSTROPHE = str.maketrans('’', "'")
# Increase when the model or its cached files change form, to build them again
_FORMAT = 2


def _normalize(word: str) -> str:
    return unicodedata.normalize('NFC', word).casefold().translate(_APOSTROPHE)


def letter_runs(word: str) -> list[str]:
    """Runs of letters (and their combining marks) in a word, normalized."""
    word = _normalize(word)
    if word.isalpha():
        return [word]
    # \w does not match combining marks, so a letter stands in for each of them
    letters = ''.join('a' if unicodedata.category(c)[0] == 'M' else c for c in word)
    return [word[m.start() : m.end()] for m in _LETTER_RUN.finditer(letters)]


class NgramModel:
    """An interpolated character trigram model with a unigram baseline."""

    def __init__(
        self,
        uni: Counter[str],
        bi: dict[str, Counter[str]],
        tri: dict[str, Counter[str]],
    ):
        self.uni = uni
        self.bi = bi
        self.tri = tri
        self._uni_total = sum(uni.values())
        self._bi_totals = {k: sum(v.values()) for k, v in bi.items()}
        self._tri_totals = {k: sum(v.values()) for k, v in tri.items()}
        self._vocab = len(uni) + 1  # one slot for every unseen character

    @classmethod
    def from_words(cls, words: Iterable[str]) -> NgramModel:
        """Train from an iterable of words (each word counted once per mention)."""
        uni: Counter[str] = Counter()
        bi: dict[str, Counter[str]] = {}
        tri: dict[str, Counter[str]] = {}
        for word in words:
            for run in letter_runs(word):
                seq = _BOS + _BOS + run + _EOS
                for i in range(2, len(seq)):
                    c = seq[i]
                    uni[c] += 1
                    bi.setdefault(seq[i - 1], Counter())[c] += 1
                    tri.setdefault(seq[i - 2 : i], Counter())[c] += 1
        return cls(uni, bi, tri)

    def _p_uni(self, c: str) -> float:
        return (self.uni.get(c, 0) + 1) / (self._uni_total + self._vocab)

    def _p_interp(self, ctx: str, c: str) -> float:
        p = 0.0
        mass = 0.0
        tri = self.tri.get(ctx)
        if tri is not None:
            p += _LAMBDAS[0] * tri.get(c, 0) / self._tri_totals[ctx]
            mass += _LAMBDAS[0]
        bi = self.bi.get(ctx[-1])
        if bi is not None:
            p += _LAMBDAS[1] * bi.get(c, 0) / self._bi_totals[ctx[-1]]
            mass += _LAMBDAS[1]
        p += _LAMBDAS[2] * self._p_uni(c)
        mass += _LAMBDAS[2]
        return p / mass

    def coverage(self, word: str) -> float:
        """Share of the word's letters that this model has seen."""
        letters = ''.join(letter_runs(word))
        if not letters:
            return 0.0
        return sum(1 for c in letters if c in self.uni) / len(letters)

    def llr(self, word: str) -> float | None:
        """Log-likelihood ratio (nats) of the word's letter order.

        None if the word has no letters, or too few of them are known to the
        model to judge (another script or language).
        """
        runs = letter_runs(word)
        if not runs:
            return None
        letters = ''.join(runs)
        if sum(1 for c in letters if c in self.uni) < _MIN_COVERAGE * len(letters):
            return None
        total = 0.0
        for run in runs:
            seq = _BOS + _BOS + run + _EOS
            for i in range(2, len(seq)):
                c = seq[i]
                total += math.log(self._p_interp(seq[i - 2 : i], c))
                total -= math.log(self._p_uni(c))
        return total

    def save(self, path: Path) -> None:
        """Write the model's counts as gzipped JSON."""
        data = {'uni': self.uni, 'bi': self.bi, 'tri': self.tri}
        with gzip.open(path, 'wt', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, separators=(',', ':'))

    @classmethod
    def load(cls, path: Path) -> NgramModel:
        """Read a model written by :meth:`save`."""
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            data = json.load(f)
        return cls(
            Counter(data['uni']),
            {k: Counter(v) for k, v in data['bi'].items()},
            {k: Counter(v) for k, v in data['tri'].items()},
        )


class Lexicon:
    """A set of known words, compared case-insensitively."""

    def __init__(self, words: Iterable[str]):
        self.words = frozenset(_normalize(w) for w in words)

    def __contains__(self, word: str) -> bool:
        return _normalize(word) in self.words


def _user_cache() -> Path:
    """Where models are cached for this user."""
    from ocrmypdf.rapidocr.models import _user_cache_dir

    return _user_cache_dir() / 'plausibility'


def _temp_cache() -> Path:
    """Where models are cached when the user's cache is not writable.

    A directory of this user's own in the system's temporary directory, as
    for a service account without a home directory.
    """
    owner = str(os.getuid()) if hasattr(os, 'getuid') else getpass.getuser()
    return Path(tempfile.gettempdir()) / f'ocrmypdf-{owner}' / 'plausibility'


def _private(path: Path, *, create: bool) -> bool:
    """Whether a directory in the temporary directory is this user's alone.

    Anyone can create directories there, so one that another user could
    write to is not trusted with models.
    """
    parent = path.parent
    try:
        if create:
            parent.mkdir(mode=0o700, exist_ok=True)
        st = parent.lstat()
    except OSError:
        return False
    if not hasattr(os, 'getuid'):
        return parent.is_dir()
    return (
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.getuid()
        and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    )


def _cache_dirs(*, create: bool = False) -> list[Path]:
    """Directories to cache models in, in order of preference."""
    dirs = [_user_cache()]
    temp = _temp_cache()
    if _private(temp, create=create):
        dirs.append(temp)
    return dirs


def _traineddata(lang: str) -> Path:
    return tessdata_dir() / f'{lang}.traineddata'


def _stamp(lang: str) -> str:
    """Identify the language data a model is built from, and the model's form.

    Raises:
        FileNotFoundError: The language is not installed.
    """
    traineddata = _traineddata(lang)
    try:
        st = traineddata.stat()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"language {lang} is not installed: there is no {traineddata}"
        ) from None
    source = f'{_FORMAT}:{st.st_size}:{int(st.st_mtime)}'
    return hashlib.blake2b(source.encode(), digest_size=6).hexdigest()


def _paths(cache: Path, lang: str, stamp: str) -> tuple[Path, Path]:
    return (
        cache / f'{lang}.{stamp}.ngram.json.gz',
        cache / f'{lang}.{stamp}.words.txt.gz',
    )


def _remove_stale(cache: Path, lang: str, keep: tuple[Path, Path]) -> None:
    """Remove models of a language built from other language data."""
    stale = [
        *cache.glob(f'{lang}.*.ngram.json.gz'),
        *cache.glob(f'{lang}.*.words.txt.gz'),
        cache / f'{lang}.ngram.json.gz',  # from before models were stamped
        cache / f'{lang}.words.txt.gz',
    ]
    for path in stale:
        if path not in keep:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


def _save(
    cache: Path, lang: str, stamp: str, model: NgramModel, words: list[str]
) -> None:
    """Save a model to a cache directory."""
    model_path, words_path = _paths(cache, lang, stamp)
    cache.mkdir(parents=True, exist_ok=True)
    # Write each file whole under a temporary name, then rename it, so that a
    # process reading the cache never sees a partly written one
    tag = f'.{os.getpid()}.{threading.get_ident()}.partial'
    model_partial = model_path.with_name(model_path.name + tag)
    words_partial = words_path.with_name(words_path.name + tag)
    try:
        model.save(model_partial)
        with gzip.open(words_partial, 'wt', encoding='utf-8') as f:
            f.write('\n'.join(words))
        words_partial.replace(words_path)
        model_partial.replace(model_path)
    finally:
        model_partial.unlink(missing_ok=True)
        words_partial.unlink(missing_ok=True)
    _remove_stale(cache, lang, keep=(model_path, words_path))


# Where Tesseract 4, which does not report it, usually keeps its language data
_USUAL_TESSDATA = (
    '/usr/share/tesseract-ocr/*/tessdata',
    '/usr/share/tessdata',
    '/usr/local/share/tessdata',
    '/usr/local/share/tesseract-ocr/*/tessdata',
)


def _run(args: list) -> subprocess.CompletedProcess:
    """Run a Tesseract program, found as OCRmyPDF finds it, as on Windows."""
    from ocrmypdf.subprocess import run

    return run(args, capture_output=True, check=True)


def _find_program(name: str) -> str | None:
    """The path to a program, found as :func:`_run` would find it."""
    args = [name]
    if sys.platform == 'win32':
        from ocrmypdf.subprocess._windows import fix_windows_args

        args = fix_windows_args(name, args, os.environ)
    return shutil.which(args[0])


def word_list_tools_available() -> bool:
    """Whether Tesseract's tools to read word lists are installed."""
    return all(
        _find_program(tool)
        for tool in ('tesseract', 'combine_tessdata', 'dawg2wordlist')
    )


def _list_langs_output() -> str:
    from ocrmypdf._exec.tesseract import list_languages_output

    return list_languages_output()


def _has_languages(path: Path) -> bool:
    return path.is_dir() and any(path.glob('*.traineddata'))


def tessdata_dir() -> Path:
    """Where Tesseract finds its language data.

    Tesseract 5 reports it. For Tesseract 4, which does not, this is
    ``TESSDATA_PREFIX`` if set, or else where Tesseract is usually installed.

    Raises:
        FileNotFoundError: The language data was not found.
    """
    if m := re.search(r'"(.+?)"', _list_langs_output()):
        return Path(m.group(1))
    if (prefix := os.environ.get('TESSDATA_PREFIX')) and _has_languages(Path(prefix)):
        return Path(prefix)
    for pattern in map(Path, _USUAL_TESSDATA):
        root = Path(pattern.anchor)
        found = root.glob(str(pattern.relative_to(root)))
        for path in sorted(found, reverse=True):  # newest version first
            if _has_languages(path):
                return path
    raise FileNotFoundError("could not locate tessdata")


def extract_wordlist(lang: str, tessdata: Path | None = None) -> list[str]:
    """The word list embedded in ``lang.traineddata``."""
    traineddata = (tessdata / f'{lang}.traineddata') if tessdata else _traineddata(lang)
    for tool in ('combine_tessdata', 'dawg2wordlist'):
        if not _find_program(tool):
            raise FileNotFoundError(f"{tool} is not installed")
    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp) / lang
        _run(['combine_tessdata', '-u', os.fspath(traineddata), f'{prefix}.'])
        # The LSTM engine's word list, or else the legacy engine's, which
        # data from tesseract-ocr/tessdata may carry instead
        for unicharset, dawg in (
            (Path(f'{prefix}.lstm-unicharset'), Path(f'{prefix}.lstm-word-dawg')),
            (Path(f'{prefix}.unicharset'), Path(f'{prefix}.word-dawg')),
        ):
            if unicharset.exists() and dawg.exists():
                break
        else:
            raise FileNotFoundError(f"{traineddata} has no word list")
        wordlist = Path(tmp) / 'words.txt'
        _run(['dawg2wordlist', unicharset, dawg, wordlist])
        return wordlist.read_text(encoding='utf-8').split()


@cache
def load_language(lang: str) -> tuple[NgramModel, Lexicon]:
    """The n-gram model and lexicon for an installed Tesseract language.

    Built from the language's word list the first time, which takes a few
    seconds, and cached.

    Raises:
        FileNotFoundError: The language is not installed, has no word list,
            or Tesseract's tools to read it are missing.
    """
    stamp = _stamp(lang)
    for cache_dir in _cache_dirs():
        model_path, words_path = _paths(cache_dir, lang, stamp)
        if model_path.exists() and words_path.exists():
            with gzip.open(words_path, 'rt', encoding='utf-8') as f:
                words = f.read().split()
            return NgramModel.load(model_path), Lexicon(words)
    log.info("Building OCR plausibility model for language %s", lang)
    words = extract_wordlist(lang)
    model = NgramModel.from_words(words)
    for cache_dir in _cache_dirs(create=True):
        try:
            _save(cache_dir, lang, stamp, model, words)
        except OSError as e:
            log.debug("Could not cache the model in %s: %s", cache_dir, e)
            continue
        log.debug("Cached the model for language %s in %s", lang, cache_dir)
        break
    else:
        log.info(
            "Could not save the OCR plausibility model for language %s; "
            "it will be built again next time",
            lang,
        )
    return model, Lexicon(words)


def _installed_languages() -> set[str]:
    from ocrmypdf._exec.tesseract import get_languages

    return get_languages()


def build_languages(languages: Iterable[str] | None = None) -> list[str]:
    """Build and cache the models of these languages, or all installed ones.

    Languages already cached are not built again. When building every
    installed language, those without a word list, such as ``osd``, are
    skipped.

    Returns:
        The languages that have a model.

    Raises:
        FileNotFoundError: A language named is not installed or has no
            word list.
        subprocess.CalledProcessError: Tesseract's tools could not read the
            word list of a language named.
    """
    named = languages is not None
    built = []
    for lang in sorted(languages if languages is not None else _installed_languages()):
        try:
            load_language(lang)
        except (FileNotFoundError, subprocess.CalledProcessError) as e:
            if named:
                raise
            log.debug("No plausibility model for language %s: %s", lang, e)
            continue
        built.append(lang)
    return built
