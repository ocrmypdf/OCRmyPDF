# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Run OCRmyPDF's RapidOCR engine on corpus pages, as the pipeline runs it.

The engine gives each word the mean confidence of its own characters; in lines
with CJK, where each character is a word of its own, the character's score.
Words of lines that RapidOCR gives no word boxes for, such as table cells read
again by OCRmyPDF, keep the line's score, which is the mean of all of its
characters' scores.
"""

from __future__ import annotations

from typing import Any

#: Longest side of the image RapidOCR reads, as OCRmyPDF's default
MAX_SIDE_LEN = 2000

#: Languages RapidOCR reads here: the corpus languages whose models load
#: without optional dependencies (Arabic needs python-bidi)
LANGUAGES = frozenset(
    {'eng', 'fra', 'deu', 'spa', 'por', 'rus', 'ell', 'hin', 'chi_sim', 'jpn', 'kor'}
)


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
    page = read_page(load_page_image(job.image), config, language=job.lang)
    job.hocr.parent.mkdir(parents=True, exist_ok=True)
    partial = job.hocr.with_suffix('.partial')
    partial.write_text(ocr_tree_to_hocr(page), encoding='utf-8')
    partial.rename(job.hocr)
    return job
