# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Plain text and hOCR from an OCR tree."""

from __future__ import annotations

import html

from ocrmypdf.hocrtransform import BoundingBox, OcrElement
from ocrmypdf.rapidocr.layout import _is_row


def ocr_tree_to_text(page: OcrElement) -> str:
    """Plain text of a page.

    The lines of a paragraph go on separate lines, with a blank line between
    paragraphs. The cells of a table row go on one line, separated by spaces,
    and rows of single lines follow each other without blank lines.
    """
    out: list[str] = []
    previous_single = False
    for paragraph in page.paragraphs:
        texts = [line.get_text_recursive() for line in paragraph.children]
        single = len(texts) == 1 or _is_row(paragraph)
        if out:
            out.append('\n' if single and previous_single else '\n\n')
        out.append(' '.join(texts) if single else '\n'.join(texts))
        previous_single = single
    return ''.join(out) + '\n' if out else ''


def _bbox_title(bbox: BoundingBox | None) -> str:
    if bbox is None:
        return ''
    return (
        f'bbox {round(bbox.left)} {round(bbox.top)} '
        f'{round(bbox.right)} {round(bbox.bottom)}'
    )


def ocr_tree_to_hocr(page: OcrElement) -> str:
    """Serialize a page read by :func:`read_page` as hOCR."""
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN"',
        '    "http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">',
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">',
        '<head>',
        '<title></title>',
        '<meta http-equiv="Content-Type" content="text/html;charset=utf-8"/>',
        "<meta name='ocr-system' content='OCRmyPDF RapidOCR engine'/>",
        "<meta name='ocr-capabilities' content='ocr_page ocr_par ocr_line "
        "ocrx_word ocrp_wconf'/>",
        '</head>',
        '<body>',
    ]
    page_no = page.page_number or 0
    out.append(
        f"<div class='ocr_page' id='page_{page_no + 1}' "
        f"title='{_bbox_title(page.bbox)}; ppageno {page_no}'>"
    )
    n_line = n_word = 0
    for n_par, paragraph in enumerate(page.paragraphs, start=1):
        lang = f" lang='{paragraph.language}'" if paragraph.language else ''
        out.append(
            f"<p class='ocr_par' id='par_{page_no + 1}_{n_par}'{lang} "
            f"title='{_bbox_title(paragraph.bbox)}'>"
        )
        for line in paragraph.children:
            n_line += 1
            title = _bbox_title(line.bbox)
            if line.baseline is not None:
                slope = line.baseline.slope
                intercept = line.baseline.intercept
                if line.bbox is not None:
                    # The baseline is relative to the rounded bottom left in hOCR.
                    box = line.bbox
                    intercept += box.bottom - round(box.bottom)
                    intercept += slope * (round(box.left) - box.left)
                title += f'; baseline {slope:.8f} {intercept:.4f}'
            if line.textangle is not None:
                title += f'; textangle {line.textangle:g}'
            if line.x_size is not None and line.x_descenders is not None:
                title += (
                    f'; x_size {line.x_size:.1f}; x_descenders {line.x_descenders:.1f}'
                )
            out.append(
                f"<span class='ocr_line' id='line_{page_no + 1}_{n_line}' "
                f"title='{title}'>"
            )
            for word in line.children:
                n_word += 1
                conf = round(100 * (word.confidence or 0.0))
                out.append(
                    f"<span class='ocrx_word' id='word_{page_no + 1}_{n_word}' "
                    f"title='{_bbox_title(word.bbox)}; x_wconf {conf}'>"
                    f'{html.escape(word.text, quote=False)}</span>'
                )
            out.append('</span>')
        out.append('</p>')
    out += ['</div>', '</body>', '</html>', '']
    return '\n'.join(out)
