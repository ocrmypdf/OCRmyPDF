# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Run OCRmyPDF's RapidOCR engine on corpus pages, with true word confidences.

RapidOCR scores each character it reads. For lines of Latin letters and
digits, it groups the characters into words, but pairs the k-th word with the
k-th character's score, counting spaces, so word confidences are wrong. Here
each word's confidence is the mean of its own characters' scores; in lines
with CJK, where each character is a word of its own, the character's score.

The engine is OCRmyPDF's, as the pipeline runs it, with RapidOCR's word box
step wrapped for the duration of each page to correct its confidences. Words
of lines that RapidOCR gives no word boxes for, such as table cells read
again by OCRmyPDF, keep the line's score, which is the mean of all of its
characters' scores.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

#: Longest side of the image RapidOCR reads, as OCRmyPDF's default
MAX_SIDE_LEN = 2000

#: Languages RapidOCR reads here: the corpus languages whose models load
#: without optional dependencies (Arabic needs python-bidi)
LANGUAGES = frozenset(
    {'eng', 'fra', 'deu', 'spa', 'por', 'rus', 'ell', 'hin', 'chi_sim', 'jpn', 'kor'}
)


def word_confidences(
    text: str, words: Sequence[Sequence[str]], confs: Sequence[float], per_char: bool
) -> list[float]:
    """True confidences of the words RapidOCR made of a line.

    Args:
        text: The line as recognized, spaces included.
        words: RapidOCR's words, as lists of their characters, in order;
            together they are the line's characters other than spaces.
        confs: Each character's score, indexed by position in ``text``.
        per_char: Whether RapidOCR returns each character as a word, as it
            does for lines with CJK.

    Returns:
        For each word, or for each character if ``per_char``, the mean score
        of its characters.

    Raises:
        ValueError: The words are not the line's characters.
    """
    if len(confs) != len(text):
        raise ValueError(f"{len(confs)} scores for {len(text)} characters")
    positions = iter(i for i, c in enumerate(text) if not c.isspace())
    out: list[float] = []
    for word in words:
        scores = []
        for char in word:
            i = next(positions, None)
            if i is None or text[i] != char:
                raise ValueError(f"word {''.join(word)!r} is not in {text!r}")
            scores.append(float(confs[i]))
        if per_char:
            out.extend(scores)
        else:
            out.append(sum(scores) / len(scores))
    return out


@contextmanager
def corrected_word_confidences() -> Iterator[None]:
    """Give RapidOCR's words their own characters' mean confidence."""
    from rapidocr.cal_rec_boxes.main import CalRecBoxes
    from rapidocr.ch_ppocr_rec.typings import WordType

    original = CalRecBoxes.cal_ocr_word_box

    def cal_ocr_word_box(
        self: Any,
        rec_txt: str,
        bbox: Any,
        word_info: Any,
        return_single_char_box: bool = False,
    ) -> Any:
        contents, boxes, confs = original(
            self, rec_txt, bbox, word_info, return_single_char_box
        )
        if not contents:
            return contents, boxes, confs
        all_en_num = all(t is WordType.EN_NUM for t in word_info.word_types)
        corrected = word_confidences(
            rec_txt,
            word_info.words,
            word_info.confs,
            per_char=return_single_char_box or not all_en_num,
        )
        if len(corrected) != len(contents):
            raise ValueError(f"{len(corrected)} scores for {len(contents)} words")
        return contents, boxes, corrected

    CalRecBoxes.cal_ocr_word_box = cal_ocr_word_box  # type: ignore[method-assign]
    try:
        yield
    finally:
        CalRecBoxes.cal_ocr_word_box = original  # type: ignore[method-assign]


def run_rapidocr(job: Any) -> Any:
    """OCR a corpus job's image into its hOCR file, unless already done.

    Each process keeps its own RapidOCR engine, on one thread.
    """
    from ocrmypdf.rapidocr.engine import EngineConfig, load_page_image, read_page
    from ocrmypdf.rapidocr.languages import rec_model_for_languages
    from ocrmypdf.rapidocr.output import ocr_tree_to_hocr

    if job.hocr.exists() or job.lang not in LANGUAGES:
        return job
    config = EngineConfig(MAX_SIDE_LEN, rec_model_for_languages([job.lang]))
    with corrected_word_confidences():
        page = read_page(load_page_image(job.image), config, language=job.lang)
    job.hocr.parent.mkdir(parents=True, exist_ok=True)
    partial = job.hocr.with_suffix('.partial')
    partial.write_text(ocr_tree_to_hocr(page), encoding='utf-8')
    partial.rename(job.hocr)
    return job
