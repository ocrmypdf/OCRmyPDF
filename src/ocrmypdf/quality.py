# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Measure the plausibility of OCR output and existing text layers.

:class:`Scorer` turns text, or OCR output with its measurements, into
:class:`Evidence`, which estimates the fraction of lines that are plausible
text, with a credible interval, at any scale from a line to a document.
:func:`assess` is the shortcut for a block of text.

The models of each language are built from Tesseract's word lists the first
time the language is used, and cached. To build them in advance, as when
preparing a container image, run::

    python -m ocrmypdf.quality build [LANGUAGE ...]

With no languages named, every installed language with a word list is built.

This API is provisional: it may change in minor releases until it settles.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import warnings
from collections.abc import Iterable, Sequence

from ocrmypdf._plausibility import (
    JEFFREYS,
    UNIFORM,
    BetaPrior,
    Classification,
    Evidence,
    Ruling,
    Verdict,
)
from ocrmypdf._plausibility._ngram import build_languages
from ocrmypdf._plausibility._scorer import Scorer

__all__ = [
    'JEFFREYS',
    'UNIFORM',
    'BetaPrior',
    'Classification',
    'Evidence',
    'OcrQualityDictionary',
    'Ruling',
    'Scorer',
    'Verdict',
    'assess',
    'build_languages',
]


def assess(text: str, languages: Sequence[str] = ('eng',)) -> Ruling:
    """Rule on whether text, one line per line, is plausible.

    Args:
        text: The text, with its line breaks. Each line is one observation,
            so text without line breaks is too little to rule on.
        languages: Tesseract language codes of the text. Their word lists,
            from the installed tessdata, model what words look like.
    """
    return Scorer(languages).evidence(text).rule()


class OcrQualityDictionary:
    """Manages a dictionary for simple OCR quality checks.

    .. deprecated:: 17.16
        Use :class:`Scorer` or :func:`assess`.
    """

    def __init__(self, *, wordlist: Iterable[str]):
        """Construct a dictionary from a list of words.

        Words for which capitalization is important should be capitalized in the
        dictionary. Words that contain spaces or other punctuation will never match.
        """
        warnings.warn(
            "OcrQualityDictionary is deprecated; use ocrmypdf.quality.Scorer "
            "or ocrmypdf.quality.assess",
            DeprecationWarning,
            stacklevel=2,
        )
        self.dictionary = set(wordlist)

    def measure_words_matched(self, ocr_text: str) -> float:
        """Check how many unique words in the OCR text match a dictionary.

        Words with mixed capitalized are only considered a match if the test word
        matches that capitalization.

        Returns:
            number of words that match / number
        """
        text = re.sub(r"[0-9_]+", ' ', ocr_text)
        text = re.sub(r'\W+', ' ', text)
        text_words_list = re.split(r'\s+', text)
        text_words = {w for w in text_words_list if len(w) >= 3}

        matches = 0
        for w in text_words:
            if w in self.dictionary or (
                w != w.lower() and w.lower() in self.dictionary
            ):
                matches += 1
        hit_ratio = matches / len(text_words) if matches > 0 else 0.0
        return hit_ratio


def main(argv: Sequence[str] | None = None) -> int:
    """Build the models of Tesseract languages in advance."""
    parser = argparse.ArgumentParser(
        prog='python -m ocrmypdf.quality',
        description="Prepare OCRmyPDF's estimate of OCR accuracy.",
    )
    commands = parser.add_subparsers(dest='command', required=True)
    build = commands.add_parser(
        'build',
        help="build and cache the models of Tesseract languages",
        description="Build and cache the models of Tesseract languages, so "
        "that OCR runs need not build them. Languages already cached are "
        "skipped.",
    )
    build.add_argument(
        'languages',
        nargs='*',
        metavar='LANGUAGE',
        help="Tesseract language codes, such as eng or eng+fra; "
        "all installed languages if none are given",
    )
    args = parser.parse_args(argv)
    languages = [lang for arg in args.languages for lang in arg.split('+') if lang]
    try:
        built = build_languages(languages or None)
    except FileNotFoundError as e:
        print(f"Could not build the model: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(
            f"Could not read the word list of {', '.join(languages)}: {e}",
            file=sys.stderr,
        )
        return 1
    if built:
        print(f"OCR plausibility models ready for: {', '.join(built)}")
    else:
        print("No installed language has a word list to build a model from")
    return 0


if __name__ == '__main__':
    sys.exit(main())
