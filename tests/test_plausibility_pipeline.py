# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Plausibility scoring of each page's OCR in the pipeline."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ocrmypdf._pipeline import OcrEngineOutput
from ocrmypdf._plausibility import Estimate, Evidence
from ocrmypdf._plausibility import _pipeline as plaus
from ocrmypdf.builtin_plugins.null_ocr import NullOcrEngine
from ocrmypdf.builtin_plugins.tesseract_ocr import TesseractOcrEngine
from ocrmypdf.hocrtransform import HocrParser

from .conftest import run_ocrmypdf_api

ENGLISH = (
    "The committee met on Tuesday to review the budget for the coming year.\n"
    "Members agreed that the library should open longer hours in winter.\n"
)


@pytest.fixture
def text_file(tmp_path) -> Path:
    path = tmp_path / 'page.txt'
    path.write_text(ENGLISH, encoding='utf-8')
    return path


class TestConfidenceProfile:
    def test_tesseract(self):
        assert TesseractOcrEngine.confidence_profile() == 'tesseract'

    def test_engine_without_profile(self):
        assert NullOcrEngine.confidence_profile() is None


class TestScorerFor:
    def test_skips_languages_without_a_model(self):
        scorer = plaus.scorer_for(('eng', 'no_such_language'), 'tesseract')
        assert scorer is not None
        assert scorer.languages == ['eng']

    def test_none_when_no_language_has_a_model(self):
        assert plaus.scorer_for(('no_such_language',), 'tesseract') is None

    def test_engine_chooses_confidence_tables(self):
        assert plaus.scorer_for(('eng',), 'tesseract').mark_calibration is not None
        assert plaus.scorer_for(('eng',), None).mark_calibration is None


class TestPageEvidence:
    def test_from_hocr(self, resources, text_file):
        output = OcrEngineOutput(text=text_file, ocr=resources / 'latin.hocr')
        ev = plaus.page_evidence(output, ('eng',), 'tesseract')
        assert ev is not None
        assert ev.tokens > 0
        assert ev.lines > 0

    def test_from_ocr_tree(self, resources, text_file):
        tree = HocrParser(resources / 'latin.hocr').parse()
        from_tree = plaus.page_evidence(
            OcrEngineOutput(text=text_file, ocr_tree=tree), ('eng',), 'tesseract'
        )
        from_hocr = plaus.page_evidence(
            OcrEngineOutput(text=text_file, ocr=resources / 'latin.hocr'),
            ('eng',),
            'tesseract',
        )
        assert from_tree is not None and from_hocr is not None
        assert from_tree.tokens == from_hocr.tokens

    def test_from_text_when_renderer_gives_a_pdf(self, tmp_path, text_file):
        pdf = tmp_path / 'page.pdf'
        pdf.write_bytes(b'%PDF-1.7\n')
        ev = plaus.page_evidence(
            OcrEngineOutput(text=text_file, ocr=pdf), ('eng',), 'tesseract'
        )
        assert ev is not None
        assert ev.lines == 2

    def test_none_without_a_model(self, text_file):
        output = OcrEngineOutput(text=text_file)
        assert plaus.page_evidence(output, ('no_such_language',), None) is None

    def test_unreadable_output_is_not_an_error(self, tmp_path):
        output = OcrEngineOutput(text=tmp_path / 'missing.txt')
        assert plaus.page_evidence(output, ('eng',), 'tesseract') is None


class TestReport:
    def _evidence(self, text: str) -> Evidence:
        scorer = plaus.scorer_for(('eng',), 'tesseract')
        assert scorer is not None
        return scorer.evidence(text)

    def test_reports_estimated_accuracy(self, caplog):
        pages = {0: self._evidence(ENGLISH), 1: self._evidence(ENGLISH)}
        with caplog.at_level(logging.INFO, logger=plaus.log.name):
            plaus.report(pages)
        messages = [r.getMessage() for r in caplog.records]
        assert any(m.startswith("Estimated OCR accuracy") for m in messages)

    def test_omits_an_interval_narrower_than_a_point(self, caplog, monkeypatch):
        tight = Estimate(0.881, 0.879, 0.884)
        monkeypatch.setattr(Evidence, 'overall_accuracy', lambda self: tight)
        with caplog.at_level(logging.INFO, logger=plaus.log.name):
            plaus.report({0: self._evidence(ENGLISH)})
        message = caplog.records[0].getMessage()
        assert message == "Estimated OCR accuracy: 88% of words correct"

    def test_nothing_to_report(self, caplog):
        with caplog.at_level(logging.DEBUG, logger=plaus.log.name):
            plaus.report({})
        assert not caplog.records

    def test_names_pages_that_are_not_text(self, caplog):
        garbage = "xq#zv ~kj%w pf]]r @@hh\n" * 12
        pages = {0: self._evidence(ENGLISH * 6), 3: self._evidence(garbage)}
        with caplog.at_level(logging.INFO, logger=plaus.log.name):
            plaus.report(pages)
        messages = ' '.join(r.getMessage() for r in caplog.records)
        assert "4" in messages


def test_pipeline_reports_estimated_accuracy(resources, outpdf, caplog):
    with caplog.at_level(logging.INFO):
        run_ocrmypdf_api(
            resources / 'linn.pdf',
            outpdf,
            '--force-ocr',
            '--output-type',
            'pdf',
            '--optimize',
            '0',
        )
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Estimated OCR accuracy") for m in messages)
