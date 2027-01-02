# SPDX-FileCopyrightText: 2026 Naman Chawla
# SPDX-License-Identifier: MPL-2.0

"""Tests for OCR text that is hidden because the scan is painted over it."""

from __future__ import annotations

import pikepdf
import pytest
from pdfminer.high_level import extract_text
from pikepdf import Dictionary, Name

from ocrmypdf._covered_text import hide_covered_text

from .conftest import check_ocrmypdf

TEXT = b'BT /F0 12 Tf 72 720 Td (old) Tj ET\n'
SCAN = b'q 612 0 0 792 0 0 cm /Scan Do Q\n'


@pytest.fixture
def pdf():
    with pikepdf.new() as pdf:
        yield pdf


def _add_page(pdf, content, **image_keys):
    """Add a Letter page that can draw an opaque image called /Scan."""
    page = pdf.add_blank_page(page_size=(612, 792))
    scan = pdf.make_stream(
        b'\xff',
        Subtype=Name.Image,
        Width=1,
        Height=1,
        ColorSpace=Name.DeviceGray,
        BitsPerComponent=8,
        **image_keys,
    )
    page.Resources = Dictionary(
        XObject=Dictionary(Scan=scan),
        ExtGState=Dictionary(
            Opaque=Dictionary(ca=1, BM=Name.Normal, SMask=Name('/None')),
            Faded=Dictionary(ca=0.5),
            Blended=Dictionary(BM=Name.Multiply),
            Masked=Dictionary(SMask=Dictionary(S=Name.Alpha)),
            Overprint=Dictionary(op=True),
            OverprintAll=Dictionary(OP=True),
            OverprintStrokes=Dictionary(OP=True, op=False),
        ),
    )
    page.Contents = pdf.make_stream(content)
    return page


@pytest.mark.parametrize(
    'content',
    [
        pytest.param(TEXT + SCAN, id='page-size'),
        pytest.param(
            TEXT + b'q 611.4 0 0 791.4 0.3 0.3 cm /Scan Do Q', id='narrow-border'
        ),
        pytest.param(TEXT + b'q 0 792 -612 0 612 0 cm /Scan Do Q', id='turned'),
        pytest.param(TEXT + b'q 0 0 9 9 re W n Q ' + SCAN, id='clip-ended'),
        pytest.param(TEXT + b'q /Opaque gs ' + SCAN + b'Q', id='opaque-state'),
        pytest.param(
            TEXT + b'q /OverprintStrokes gs ' + SCAN + b'Q', id='overprinted-strokes'
        ),
        pytest.param(TEXT + b'/Artifact BMC ' + SCAN + b'EMC', id='marked-content'),
    ],
)
def test_text_under_page_image(pdf, content):
    assert hide_covered_text(pdf, _add_page(pdf, content))


@pytest.mark.parametrize(
    'content',
    [
        pytest.param(SCAN + TEXT, id='text-over-image'),
        pytest.param(b'3 Tr ' + TEXT + SCAN, id='already-invisible'),
        pytest.param(TEXT + b'q 612 0 0 700 0 0 cm /Scan Do Q', id='part-of-page'),
        pytest.param(TEXT + b'q 612 0 0 0 0 0 cm /Scan Do Q', id='flat-image'),
        pytest.param(TEXT + b'q 0 0 9 9 re W n ' + SCAN + b'Q', id='clipped'),
        pytest.param(TEXT + b'q 7 Tr ' + TEXT + SCAN + b'Q', id='clipped-by-text'),
        pytest.param(TEXT + b'q /Faded gs ' + SCAN + b'Q', id='transparent'),
        pytest.param(TEXT + b'q /Blended gs ' + SCAN + b'Q', id='blended'),
        pytest.param(TEXT + b'q /Masked gs ' + SCAN + b'Q', id='soft-mask'),
        pytest.param(TEXT + b'q /Overprint gs ' + SCAN + b'Q', id='overprint'),
        pytest.param(TEXT + b'q /OverprintAll gs ' + SCAN + b'Q', id='overprint-all'),
        pytest.param(TEXT + b'/OC /Layer BDC ' + SCAN + b'EMC', id='optional-content'),
    ],
)
def test_text_that_may_be_seen(pdf, content):
    page = _add_page(pdf, content)
    assert not hide_covered_text(pdf, page)
    assert page.Contents.read_bytes() == content


@pytest.mark.parametrize(
    'image_keys',
    [
        {'ImageMask': True},
        {'SMask': Dictionary()},
        {'Mask': [0, 0]},
        {'SMaskInData': 1},
        {'OC': Dictionary()},
    ],
    ids=lambda keys: next(iter(keys)),
)
def test_image_that_may_be_seen_through(pdf, image_keys):
    assert not hide_covered_text(pdf, _add_page(pdf, TEXT + SCAN, **image_keys))


def _separation(name):
    return [Name.Separation, name, Name.DeviceGray, Dictionary()]


@pytest.mark.parametrize(
    'colorspace',
    [
        _separation(Name('/None')),
        _separation(Name.Spot),
        [Name.DeviceN, [Name('/None')], Name.DeviceGray, Dictionary()],
        [Name.Indexed, _separation(Name('/None')), 0, b'\0'],
    ],
    ids=['none', 'spot', 'device-n', 'indexed'],
)
def test_image_in_separation_inks_may_be_seen_through(pdf, colorspace):
    page = _add_page(pdf, TEXT + SCAN)
    page.Resources.XObject.Scan.ColorSpace = pikepdf.Array(colorspace)
    assert not hide_covered_text(pdf, page)


def test_indexed_image_hides_text(pdf):
    page = _add_page(pdf, TEXT + SCAN)
    page.Resources.XObject.Scan.ColorSpace = pikepdf.Array(
        [Name.Indexed, Name.DeviceGray, 0, b'\0']
    )
    assert hide_covered_text(pdf, page)


def test_text_outside_crop_box_is_kept(pdf):
    """Text in the margin is not under an image that only fills the crop box."""
    page = _add_page(pdf, TEXT + b'q 400 0 0 600 100 100 cm /Scan Do Q')
    page.cropbox = (100, 100, 500, 700)
    assert not hide_covered_text(pdf, page)


def test_image_covers_more_than_crop_box(pdf):
    page = _add_page(pdf, TEXT + SCAN)
    page.cropbox = (100, 100, 500, 700)
    assert hide_covered_text(pdf, page)


def test_rendering_mode_is_restored(pdf):
    """Text after the image is shown in the mode set before it."""
    page = _add_page(pdf, b'2 Tr BT (old) Tj 1 Tr (old) Tj ET ' + SCAN + TEXT)
    assert hide_covered_text(pdf, page)
    assert page.Contents.read_bytes().split(b'\n')[:10] == [
        *(b'2 Tr', b'BT', b'3 Tr', b'(old) Tj', b'2 Tr'),
        *(b'1 Tr', b'3 Tr', b'(old) Tj', b'1 Tr', b'ET'),
    ]
    assert page.Contents.read_bytes().endswith(b'(old) Tj\nET')


@pytest.fixture
def covered_ocr(resources, tmp_path):
    """Two scanned pages with ordinary text painted under them."""
    path = tmp_path / 'covered.pdf'
    with pikepdf.open(resources / 'ccitt.pdf') as pdf:
        pdf.pages.append(pdf.pages[0])
        for page in pdf.pages:
            page.Resources.Font = Dictionary(
                F0=Dictionary(
                    Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica
                )
            )
            text = b"(Rubbish Rubbish Rubbish) ' " * 24
            page.contents_add(
                b'BT /F0 30 Tf 30 TL 20 780 Td ' + text + b'ET', prepend=True
            )
        pdf.save(path)
    return path


def test_redo_ocr_replaces_covered_text(covered_ocr, outpdf):
    check_ocrmypdf(covered_ocr, outpdf, '--redo-ocr', '--output-type', 'pdf')
    text = extract_text(outpdf)
    assert 'Rubbish' not in text
    assert text.count('Track MIDI Sequence Recorder') == 2


def test_strip_removes_covered_text(covered_ocr, outpdf):
    check_ocrmypdf(covered_ocr, outpdf, '--mode', 'strip', '--output-type', 'pdf')
    assert extract_text(outpdf).strip() == ''


@pytest.mark.parametrize('pages', ['2', 'end'])
def test_covered_text_on_other_pages_is_kept(covered_ocr, outpdf, pages):
    args = ('--mode', 'strip', '--pages', pages, '--output-type', 'pdf')
    check_ocrmypdf(covered_ocr, outpdf, *args)
    with pikepdf.open(covered_ocr) as before, pikepdf.open(outpdf) as after:
        assert [part.read_bytes() for part in after.pages[0].Contents] == [
            part.read_bytes() for part in before.pages[0].Contents
        ]
    assert extract_text(outpdf, page_numbers=[1]).strip() == ''
