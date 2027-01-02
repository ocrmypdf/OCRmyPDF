# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Per-token signals of text plausibility.

Each signal maps a token to a log-likelihood ratio in nats, text versus not
text, or to None when it has nothing to say. The magnitudes here are hand-set
starting points, meant to be recalibrated against labelled data.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass
class Token:
    """A token (word) and whatever measurements came with it."""

    text: str
    confidence: float | None = None
    """OCR confidence, 0 to 1."""
    width: float | None = None
    """Width of the word's box, in pixels."""
    height: float | None = None
    """Height of the word's box, in pixels."""
    line_height: float | None = None
    """Height of the line the word sits on, in pixels."""


# --- scripts ---------------------------------------------------------------

_CJK_SCRIPTS = frozenset(
    {
        'CJK',
        'HIRAGANA',
        'KATAKANA',
        'KATAKANA-HIRAGANA',  # the prolonged sound mark, as in データ
        'HANGUL',
        'IDEOGRAPHIC',
    }
)
_NAME_PREFIXES = ('FULLWIDTH', 'HALFWIDTH', 'MATHEMATICAL', 'SMALL', 'CAPITAL')

# The micro sign stands for the Greek mu, but it is used as a unit prefix in
# otherwise Latin words (µm, µg), and Unicode gives it Script=Common, like the
# digits: it is no evidence of a script.
_SCRIPTLESS = frozenset('\u00b5')


def _base_letter(char: str) -> str:
    """The letter a compatibility letter stands for, or the letter itself.

    Letters such as ª, º, Å, ⁿ and the mathematical alphanumeric symbols are
    named for what they stand for instead of for a script, so their own names
    say nothing about their script; the letters they decompose to do.
    """
    if not unicodedata.decomposition(char):
        return char
    for base in unicodedata.normalize('NFKD', char):
        if unicodedata.category(base) in ('Lu', 'Ll', 'Lt', 'Lo'):
            return base
    return char


def script_of(char: str) -> str | None:
    """Approximate Unicode script of a letter, or None for non-letters."""
    if not unicodedata.category(char).startswith('L') or char in _SCRIPTLESS:
        return None
    try:
        words = unicodedata.name(char).split()
        if words[0] != 'MODIFIER':
            words = unicodedata.name(_base_letter(char)).split()
    except ValueError:
        return None
    while len(words) > 1 and words[0] in _NAME_PREFIXES:
        words = words[1:]
    script = words[0]
    if script in _CJK_SCRIPTS:
        return 'CJK'
    if script == 'MODIFIER':
        return None
    return script


def _is_cjk_text(text: str) -> bool:
    scripts = {script_of(c) for c in text}
    return scripts == {'CJK'}


# --- hygiene ---------------------------------------------------------------

_ALLOWED_FORMAT = frozenset(
    '‌‍­‎‏⁠﻿'  # ZWNJ ZWJ SHY LRM RLM WJ BOM
)
_MOJIBAKE = re.compile(r'[ÃÂÐÑØÙ][\u0080-¿]|â€|Ã[ -ÿ]|ï¿½')


def hygiene(token: Token) -> float:
    """Character-level damage: replacement chars, private use, mojibake."""
    penalty = 0.0
    for c in token.text:
        if c == '\ufffd':
            penalty -= 4.0
            continue
        cat = unicodedata.category(c)
        if cat in ('Co', 'Cn', 'Cs') or (cat == 'Cc' and c not in '\t\n\r'):
            penalty -= 3.0
        elif cat == 'Cf' and c not in _ALLOWED_FORMAT:
            penalty -= 1.0
    if _MOJIBAKE.search(token.text):
        penalty -= 3.0
    if penalty:
        return penalty
    return 0.15  # clean text is likelier from text than from damage


# --- shape -----------------------------------------------------------------

_LEADING = '"\'“”‘’«»„‚([{¿¡<'
_TRAILING = '"\'“”‘’«»)]}.,;:!?…>'

_GROUPED = r'\d{1,3}(?:[,.\'   ]\d{3})+'
_AMOUNT = (
    r'[-+−±]?(?:[$€£¥₹¢₩₽]|US\$)?[-+−]?'
    rf'(?:{_GROUPED}|\d+)(?:[.,]\d+)?(?:%|‰|[.,]-|[$€£¥])?'
)
_NUMBER_FORMS = [
    _AMOUNT,
    r'\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}',  # dates
    r'\d{1,2}[:h]\d{2}(?::\d{2})?(?:[ap]\.?m\.?)?',  # times
    r'\d+(?:st|nd|rd|th|e|er|re|ère|ème|eme|º|ª|°|\.)',  # ordinals
    r'\d+(?:[.,]\d+)?(?:mm|cm|km|m|kg|mg|g|ml|cl|l|h|min|s|ms|kb|mb|gb|tb|px'
    r'|pt|°c|°f|°|kw|kwh|w|v|a|hz|khz|mhz|ghz|x)',  # quantities with units
    r'\+?\d[\d().\- ]{5,}\d',  # phone numbers
    r'v?\d+(?:\.\d+){2,}',  # versions, section numbers
    r'\d+(?:[.,]\d+)?[-–]\d+(?:[.,]\d+)?',  # ranges
    r'\d+/\d+',  # fractions
    r'[-+−]?\d+(?:[.,]\d+)?e[-+−]?\d+',  # scientific notation
]
_NUMBER = re.compile('(?:' + '|'.join(_NUMBER_FORMS) + ')', re.IGNORECASE)
_CODE = re.compile(
    r'[A-Z]{1,6}[-/]?\d+(?:[-/][A-Z0-9]+)*[A-Z]?|\d+[A-Z]{1,3}|[A-Z]\d[A-Z0-9]*'
)
_INTERIOR_OK = frozenset("-'’./&@_:+·,#")
_NEUTRAL_PUNCT = frozenset('-–—&•·§%/*+=…#@$€£×°±"():')
_LEADER = re.compile(r'[.\-_·…]{3,}')
_REPEAT = re.compile(r'([^\W\d_])\1{3,}')


def _belongs_in_word(char: str) -> bool:
    """Whether a character may stand inside a word.

    Many scripts spell words with combining marks and joiners, which are
    neither letters nor digits.
    """
    return (
        char.isalnum()
        or char in _INTERIOR_OK
        or char in _ALLOWED_FORMAT
        or unicodedata.category(char).startswith('M')
    )


def _strip_wrapping(text: str) -> str:
    start, end = 0, len(text)
    while start < end and text[start] in _LEADING:
        start += 1
    while end > start and text[end - 1] in _TRAILING:
        end -= 1
    return text[start:end]


def _case_flips(core: str) -> tuple[int, int]:
    """Count lower-to-upper flips, and upper runs that fall back to lower."""
    letters = [c for c in core if c.isupper() or c.islower()]
    flips = 0
    relapses = 0
    for i in range(1, len(letters)):
        prev, cur = letters[i - 1], letters[i]
        if prev.islower() and cur.isupper():
            flips += 1
        elif (
            prev.isupper()
            and cur.islower()
            and i >= 2
            and letters[i - 2].isupper()
            and i != len(letters) - 1  # PDFs, MHz
        ):
            relapses += 1
    return flips, relapses


def shape(token: Token) -> float:
    """Word shape: script mixing, case, digits among letters, odd symbols."""
    text = token.text
    core = _strip_wrapping(text)
    if not core:
        core = text
    has_alnum = any(c.isalnum() for c in core)
    if not has_alnum:
        if _LEADER.fullmatch(core) or all(c in _NEUTRAL_PUNCT for c in core):
            return 0.0
        odd = len({c for c in core if c not in _NEUTRAL_PUNCT})
        return -1.5 if odd == 1 else -2.5

    if _NUMBER.fullmatch(core):
        # A bare short number is common in OCR garbage too; a date, an amount
        # or a grouped figure rarely is.
        return 1.0 if core.isdigit() and len(core) < 5 else 2.0
    if _CODE.fullmatch(core):
        return 0.5

    score = 0.0
    scripts = {s for c in core if (s := script_of(c))}
    if len(scripts) > 1:
        score -= 3.0

    has_digit = any(c.isdigit() for c in core)
    has_letter = any(c.isalpha() for c in core)
    if has_digit and has_letter:
        score -= 2.5 if any(c.islower() for c in core) else 1.5

    flips, relapses = _case_flips(core)
    if flips >= 2:
        score -= 2.0
    if relapses:
        score -= 1.0

    odd = sum(1 for c in core[1:-1] if not _belongs_in_word(c))
    if unicodedata.category(core[0]).startswith('M'):
        odd += 1  # a combining mark with nothing to combine with
    if odd:
        score -= min(3.0, 1.5 * odd)

    if _REPEAT.search(core):
        score -= 2.0

    if score < 0:
        return score
    letters = sum(1 for c in core if c.isalpha())
    return 0.1 if letters <= 1 else 0.5


# --- measurements from the OCR engine --------------------------------------


def confidence(token: Token) -> float | None:
    """The OCR engine's own confidence in the word."""
    if token.confidence is None:
        return None
    return 6.0 * (min(1.0, max(0.0, token.confidence)) - 0.75)


def _glyph_count(text: str) -> int:
    return sum(1 for c in text if not unicodedata.category(c).startswith('M'))


def geometry(token: Token) -> float | None:
    """Whether the word's box is a believable size for its characters."""
    if not (token.width and token.line_height):
        return None
    if token.height is not None and token.height < 0.25 * token.line_height:
        return -1.5
    n = _glyph_count(token.text)
    if n == 0:
        return None
    density = token.width / (n * token.line_height)
    if density < 0.12 or density > 2.5:
        return -1.0
    return 0.3


# --- tokenizing ------------------------------------------------------------


def _merge(tokens: list[Token]) -> Token:
    text = ''.join(t.text for t in tokens)
    confs = [(t.confidence, len(t.text)) for t in tokens if t.confidence is not None]
    conf = sum(c * n for c, n in confs) / sum(n for _, n in confs) if confs else None
    widths = [t.width for t in tokens if t.width is not None]
    heights = [t.height for t in tokens if t.height is not None]
    line_heights = [t.line_height for t in tokens if t.line_height is not None]
    return Token(
        text,
        confidence=conf,
        width=sum(widths) if widths else None,
        height=max(heights) if heights else None,
        line_height=line_heights[0] if line_heights else None,
    )


def tokenize(source: str | Iterable[Token]) -> list[Token]:
    """Split text into tokens, joining runs of CJK tokens into one.

    Languages written without spaces are often reported one character per
    "word"; joined, they can be judged on their character sequence.
    """
    if isinstance(source, str):
        tokens = [Token(w) for w in source.split()]
    else:
        tokens = [t for t in source if t.text.strip()]
    out: list[Token] = []
    run: list[Token] = []
    for t in tokens:
        if _is_cjk_text(_strip_wrapping(t.text) or t.text):
            run.append(t)
            continue
        if run:
            out.append(_merge(run))
            run = []
        out.append(t)
    if run:
        out.append(_merge(run))
    return out
