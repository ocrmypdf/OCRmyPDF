# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for the --sidecar output."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired

import pytest
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

import ocrmypdf
from ocrmypdf._exec import tesseract
from ocrmypdf._sidecar import read_outcome
from ocrmypdf.exceptions import BadArgsError
from ocrmypdf.pdfinfo import PdfInfo

from .conftest import check_ocrmypdf

FAKE_ENGINE = Path(__file__).parent / 'plugins' / 'ocr_gives_up.py'


def test_sidecar_pagecount(resources, outpdf):
    sidecar = outpdf.with_suffix('.txt')
    check_ocrmypdf(
        resources / '3small.pdf',
        outpdf,
        '--skip-text',
        '--sidecar',
        sidecar,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_cache.py',
    )

    pdfinfo = PdfInfo(resources / '3small.pdf')
    num_pages = len(pdfinfo)

    with sidecar.open(encoding='utf-8') as f:
        ocr_text = f.read()

    # There should a formfeed between each pair of pages, so the count of
    # formfeeds is the page count less one
    assert ocr_text.count('\f') == num_pages - 1, (
        "Sidecar page count does not match PDF page count"
    )


def test_sidecar_nonempty(resources, outpdf):
    sidecar = outpdf.with_suffix('.txt')
    check_ocrmypdf(
        resources / 'ccitt.pdf',
        outpdf,
        '--sidecar',
        sidecar,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_cache.py',
    )

    with sidecar.open(encoding='utf-8') as f:
        ocr_text = f.read()
    assert 'the' in ocr_text


@pytest.fixture
def six_pages(tmp_path):
    """Pages 1, 4, 5 are scans, 2 has text, 3 is a large scan and 6 is blank."""
    path = tmp_path / 'six_pages.pdf'
    canvas = Canvas(str(path), pagesize=(144, 144))
    for page in range(1, 7):
        if page == 2:
            canvas.drawString(20, 60, 'already text')
        elif page != 6:
            size = 1200 if page == 3 else 100
            image = Image.new('L', (size, size), color=page * 20)
            canvas.drawImage(ImageReader(image), 0, 0, 144, 144)
        canvas.showPage()
    canvas.save()
    return path


def ocr_to_json(input_file, plugins=(FAKE_ENGINE,), **kwargs):
    sidecar = BytesIO()
    ocrmypdf.ocr(
        input_file,
        BytesIO(),
        sidecar=sidecar,
        sidecar_format='json',
        output_type='pdf',
        optimize=0,
        progress_bar=False,
        use_threads=True,
        plugins=plugins,
        **kwargs,
    )
    return json.loads(sidecar.getvalue().decode('utf-8'))


def test_json_sidecar_has_one_entry_per_page(six_pages):
    result = ocr_to_json(six_pages, skip_text=True, skip_big=1)

    assert result['schema_version'] == 1
    assert result['ocrmypdf_version'] == ocrmypdf.__version__
    assert result['ocr_engine'] == {'name': 'Fake OCR', 'version': '1.2.3'}
    assert result['languages'] == ['eng']
    assert result['page_count'] == 6
    assert result['parameters']['mode'] == 'skip'
    assert result['parameters']['pages'] is None
    assert result['parameters']['skip_big'] == 1

    assert [page['page'] for page in result['pages']] == [1, 2, 3, 4, 5, 6]
    assert [page['status'] for page in result['pages']] == [
        'ocr',
        'has_text',
        'too_big',
        'ocr',
        'timeout',
        'ocr',
    ]
    # Text that looks like one of our own markers is still text
    assert result['pages'][0]['text'] == '[skipped page] 1 é\n'
    assert result['pages'][0]['reason'] is None
    for page in result['pages']:
        assert (page['text'] is None) == (page['status'] != 'ocr')
        assert (page['reason'] is None) == (page['status'] == 'ocr')


def test_json_sidecar_pages(six_pages):
    result = ocr_to_json(six_pages, pages='1,4')
    assert result['parameters']['pages'] == [1, 4]
    assert [page['status'] for page in result['pages']] == [
        'ocr',
        'skipped',
        'skipped',
        'ocr',
        'skipped',
        'skipped',
    ]


def test_json_sidecar_without_ocr_engine(six_pages):
    result = ocr_to_json(six_pages, plugins=(), ocr_engine='none', skip_text=True)
    assert [page['status'] for page in result['pages']][:3] == [
        'skipped',
        'has_text',
        'skipped',
    ]
    assert all(page['text'] is None for page in result['pages'])


def test_json_sidecar_default_filename(resources, outpdf):
    check_ocrmypdf(
        resources / 'ccitt.pdf',
        outpdf,
        '--sidecar-format',
        'json',
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_cache.py',
        '--sidecar',
    )
    result = json.loads(Path(f'{outpdf}.json').read_text(encoding='utf-8'))
    assert result['pages'][0]['status'] == 'ocr'
    assert 'the' in result['pages'][0]['text']


def test_json_sidecar_format_needs_sidecar(resources, outpdf):
    with pytest.raises(BadArgsError, match='requires --sidecar'):
        ocrmypdf.ocr(resources / 'ccitt.pdf', outpdf, sidecar_format='json')


@pytest.mark.parametrize('renderer', ['fpdf2', 'sandwich'])
@pytest.mark.parametrize(
    'error, timeout, status',
    [
        (TimeoutExpired('tesseract', 5), 5, 'timeout'),
        (TimeoutExpired('tesseract', 0), 0, 'skipped'),
        (CalledProcessError(1, 'x', output=b'Image too large'), 5, 'too_big'),
        (CalledProcessError(1, 'x', output=b'Empty page!!'), 5, 'ocr'),
    ],
)
def test_tesseract_reports_why_it_gave_up(
    monkeypatch, resources, tmp_path, renderer, error, timeout, status
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(tesseract, 'run', fail)
    generate, output = (
        (tesseract.generate_pdf, 'output_pdf')
        if renderer == 'sandwich'
        else (tesseract.generate_hocr, 'output_hocr')
    )
    generate(
        input_file=resources / 'crom.png',
        output_text=tmp_path / 'out.txt',
        languages=['eng'],
        engine_mode=None,
        tessconfig=[],
        timeout=timeout,
        pagesegmode=None,
        thresholding=0,
        user_words=None,
        user_patterns=None,
        **{output: tmp_path / 'out'},
    )
    assert read_outcome(tmp_path / 'out.txt').status == status


@pytest.mark.parametrize('renderer', ['fpdf2', 'sandwich'])
def test_json_sidecar_tesseract_timeout(six_pages, renderer):
    result = ocr_to_json(
        six_pages,
        plugins=(),
        pages='1',
        pdf_renderer=renderer,
        tesseract_timeout=0.001,
        skip_big=float('inf'),
    )
    assert result['pages'][0]['status'] == 'timeout'
    assert result['pages'][0]['text'] is None
    assert result['parameters']['tesseract_timeout'] == 0.001
    assert result['parameters']['skip_big'] is None


@pytest.mark.parametrize('renderer', ['fpdf2', 'sandwich'])
def test_json_sidecar_with_plugin_that_wraps_tesseract(resources, renderer):
    plugin = FAKE_ENGINE.with_name('tesseract_big_image_error.py')
    result = ocr_to_json(
        resources / 'ccitt.pdf', plugins=[plugin], pdf_renderer=renderer
    )
    assert result['pages'][0]['status'] == 'too_big'
    assert result['pages'][0]['text'] is None
