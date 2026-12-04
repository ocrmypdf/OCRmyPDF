# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Reading page images with RapidOCR.

The built-in RapidOCR plugin, :mod:`ocrmypdf.builtin_plugins.rapidocr_ocr`,
adapts this package to OCRmyPDF's plugin interface. A plugin that changes how
RapidOCR reads a page, such as one that cleans up the image its text detector
sees, can subclass that plugin's ``RapidOcrEngine`` and override
``detection_image``, or call :func:`read_page` itself.

Only the names below are public; the modules' other names may change.
"""

from __future__ import annotations

from ocrmypdf.rapidocr.engine import (
    EngineConfig,
    PageImage,
    load_page_image,
    read_page,
)
from ocrmypdf.rapidocr.languages import RecModel, rec_model_for_languages
from ocrmypdf.rapidocr.output import ocr_tree_to_hocr, ocr_tree_to_text

__all__ = [
    'EngineConfig',
    'PageImage',
    'RecModel',
    'load_page_image',
    'ocr_tree_to_hocr',
    'ocr_tree_to_text',
    'read_page',
    'rec_model_for_languages',
]
