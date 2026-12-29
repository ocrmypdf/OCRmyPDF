# SPDX-FileCopyrightText: 2026 Abdullah Naeem
# SPDX-License-Identifier: MIT
"""An OCR engine that recognizes page numbers, and gives up on page 5."""

from __future__ import annotations

from packaging.version import Version

from ocrmypdf import OcrEngine, OrientationConfidence, hookimpl
from ocrmypdf._sidecar import PageStatus, record_outcome


class GivesUpOcrEngine(OcrEngine):
    @staticmethod
    def version():
        return Version('1.2.3')

    @staticmethod
    def creator_tag(options):
        return 'Fake OCR 1.2.3'

    def __str__(self):
        return 'Fake OCR 1.2.3'

    @staticmethod
    def languages(options):
        return {'eng'}

    @staticmethod
    def get_orientation(input_file, options):
        return OrientationConfidence(angle=0, confidence=0.0)

    @staticmethod
    def get_deskew(input_file, options):
        return 0.0

    @staticmethod
    def generate_hocr(input_file, output_hocr, output_text, options):
        output_hocr.write_text('', encoding='utf-8')
        page = int(input_file.name[:6])
        if page == 5:
            output_text.write_text('[skipped page]', encoding='utf-8')
            record_outcome(output_text, PageStatus.timeout, 'gave up')
            return
        output_text.write_text(f'[skipped page] {page} é\n\f', encoding='utf-8')

    @staticmethod
    def generate_pdf(input_file, output_pdf, output_text, options):
        raise NotImplementedError()


@hookimpl
def get_ocr_engine():
    return GivesUpOcrEngine()
