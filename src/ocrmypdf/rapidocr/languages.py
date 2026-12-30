# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""RapidOCR's recognition models, and the languages each reads."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ocrmypdf.exceptions import BadArgsError


@dataclass(frozen=True, slots=True)
class RecModel:
    """A RapidOCR recognition model, as RapidOCR's configuration names it."""

    ocr_version: str
    model_type: str
    lang_type: str


_PPOCR_V6 = RecModel('PP-OCRv6', 'small', 'ch')

# Tesseract language codes read by the bundled multilingual PP-OCRv6 model
_V6_CODES = (
    'eng chi_sim chi_tra jpn afr aze bos cat ces cym dan deu est eus fin '
    'fra gle glg hrv hun ind isl ita kmr lat lav lit ltz mlt mri msa nld '
    'nor oci pol por que ron slk slv spa sqi srp_latn swa swe tgl tur uzb '
)
_V6_LANGUAGES = frozenset(_V6_CODES.split())


def _v5(lang_type: str) -> RecModel:
    return RecModel('PP-OCRv5', 'mobile', lang_type)


# Not here: RapidOCR's 'ka' model, which its model list calls Georgian, reads
# Kannada, and no model has the Vietnamese letters with tone marks.
_OTHER_LANGUAGES: dict[str, RecModel] = {
    'kor': _v5('korean'),
    'rus': _v5('eslav'),
    'ukr': _v5('eslav'),
    'bel': _v5('eslav'),
    'bul': _v5('cyrillic'),
    'mkd': _v5('cyrillic'),
    'srp': _v5('cyrillic'),
    'kaz': _v5('cyrillic'),
    'kir': _v5('cyrillic'),
    'mon': _v5('cyrillic'),
    'tgk': _v5('cyrillic'),
    'tat': _v5('cyrillic'),
    'uzb_cyrl': _v5('cyrillic'),
    'ara': _v5('arabic'),
    'fas': _v5('arabic'),
    'urd': _v5('arabic'),
    'uig': _v5('arabic'),
    'hin': _v5('devanagari'),
    'mar': _v5('devanagari'),
    'nep': _v5('devanagari'),
    'san': _v5('devanagari'),
    'tha': _v5('th'),
    'ell': _v5('el'),
    'tam': _v5('ta'),
    'tel': _v5('te'),
}

_LANGUAGE_MODELS: dict[str, RecModel] = {
    **dict.fromkeys(_V6_LANGUAGES, _PPOCR_V6),
    **_OTHER_LANGUAGES,
}


def rec_model_for_languages(languages: Sequence[str]) -> RecModel:
    """Choose the recognition model that reads all of the given languages.

    English is accepted alongside any other language, since every RapidOCR
    recognition model reads basic Latin text. The East Slavic model is
    replaced by the general Cyrillic model when other Cyrillic languages are
    requested too.

    Raises:
        BadArgsError: A language is unsupported, or the languages need
            different recognition models.
    """
    unsupported = [lang for lang in languages if lang not in _LANGUAGE_MODELS]
    if unsupported:
        raise BadArgsError(
            f"RapidOCR does not support these languages: {', '.join(unsupported)}"
        )
    models = {_LANGUAGE_MODELS[lang] for lang in languages if lang != 'eng'}
    if {_v5('eslav'), _v5('cyrillic')} <= models:
        models.discard(_v5('eslav'))
    if not models:
        return _PPOCR_V6
    if len(models) > 1:
        raise BadArgsError(
            "RapidOCR uses one recognition model at a time, and these languages "
            f"need different models: {', '.join(languages)}. "
            "Choose languages of a single script, or use --ocr-engine tesseract."
        )
    return models.pop()
