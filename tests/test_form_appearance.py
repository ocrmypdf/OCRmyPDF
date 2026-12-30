# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0
"""Filled form fields must still show their values once the form is gone."""

from __future__ import annotations

import logging

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String
from PIL import Image

from ocrmypdf import _forms
from ocrmypdf.builtin_plugins import pypdfium as pypdfium_plugin
from ocrmypdf.helpers import Resolution

from .conftest import check_ocrmypdf

pdfium = pytest.importorskip('pypdfium2')

NOOP = ('--plugin', 'tests/plugins/tesseract_noop.py')
PAGE = (300, 200)
FIELD = (20, 80, 220, 110)
MULTILINE, PASSWORD, COMBO = 1 << 12, 1 << 13, 1 << 17
VALUE = 'FILLEDVALUE'


def make_form(
    path,
    *,
    drawn: str | None = VALUE,
    value: str = VALUE,
    need: bool = False,
    kind: str = 'Tx',
    ff: int = 0,
    inherit: bool = False,
    xfa: bool = False,
    mediabox=(0, 0, *PAGE),
    cropbox=None,
):
    """Write a one page form whose field draws ``drawn`` but holds ``value``."""
    with Pdf.new() as pdf:
        pdf.add_blank_page(page_size=PAGE)
        page = pdf.pages[0]
        page.mediabox = Array(mediabox)
        if cropbox:
            page.cropbox = Array(cropbox)
        font = pdf.make_indirect(
            Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name.Helvetica,
                Encoding=Name.WinAnsiEncoding,
            )
        )
        page.obj.Resources = Dictionary(Font=Dictionary(F=font))
        page.obj.Contents = pdf.make_stream(b'BT /F 12 Tf 20 170 Td (PAGE) Tj ET')

        def appearance(content: bytes):
            return pdf.make_stream(
                content,
                Type=Name.XObject,
                Subtype=Name.Form,
                BBox=Array([0, 0, 200, 30]),
                Resources=Dictionary(Font=Dictionary(F=font)),
            )

        widget = Dictionary(
            Type=Name.Annot, Subtype=Name.Widget, Rect=Array(FIELD), F=4, P=page.obj
        )
        field = Dictionary(T=String('field'))
        if kind == 'Btn':
            field.FT, field.V, widget.AS = Name.Btn, Name.Yes, Name.Yes
            widget.AP = Dictionary(
                N=Dictionary(Yes=appearance(b'0 0 30 30 re f'), Off=appearance(b''))
            )
        else:
            field.FT, field.V = Name('/' + kind), String(value)
            field.DA, field.Ff = String('/F 12 Tf 0 g'), ff
            if kind == 'Ch':
                field.Opt = Array([String(value), String('other')])
            if drawn is not None:
                text = f'/Tx BMC q BT /F 12 Tf 2 10 Td ({drawn}) Tj ET Q EMC'
                widget.AP = Dictionary(N=appearance(text.encode()))
        if inherit:
            field = pdf.make_indirect(field)
            widget.Parent = field
            widget = pdf.make_indirect(widget)
            field.Kids = Array([widget])
        else:
            widget.update(field)
            field = widget = pdf.make_indirect(widget)
        page.obj.Annots = Array([widget])
        pdf.Root.AcroForm = Dictionary(
            Fields=Array([field]), DR=Dictionary(Font=Dictionary(F=font))
        )
        if need:
            pdf.Root.AcroForm.NeedAppearances = True
        if xfa:
            pdf.Root.AcroForm.XFA = pdf.make_stream(b'<xdp/>')
        pdf.save(path)
    return path


def ink(image: Image.Image, box=(18, 85, 225, 125)) -> int:
    """Count dark pixels, by default in the field of an upright 72 DPI page."""
    return sum(image.convert('L').crop(box).histogram()[:128])


def render_plain(path) -> Image.Image:
    """Render a PDF's own page content, without form field support."""
    with pdfium.PdfDocument(path) as pdf:
        return pdf[0].render(scale=1, may_draw_forms=False).to_pil().copy()


def page_text(path) -> str:
    with pdfium.PdfDocument(path) as pdf:
        return pdf[0].get_textpage().get_text_range()


def rasterize(path, outdir, *, rotation=0) -> Image.Image:
    out = outdir / 'raster.png'
    pypdfium_plugin.rasterize_pdf_page(
        input_file=path,
        output_file=out,
        raster_device='png16m',
        raster_dpi=Resolution(72, 72),
        pageno=1,
        page_dpi=None,
        rotation=rotation,
        filter_vector=False,
        stop_on_soft_error=True,
        options=None,
        use_cropbox=False,
    )
    with Image.open(out) as im:
        im.load()
        return im


class TestPypdfiumDrawsFields:
    @pytest.mark.parametrize(
        'form',
        [
            dict(),
            dict(kind='Ch', ff=COMBO),
            dict(kind='Btn'),
            dict(drawn=None),
            dict(drawn='', need=True),
        ],
        ids=['text', 'choice', 'checkbox', 'undrawn', 'empty-need'],
    )
    def test_field_drawn(self, outdir, form):
        path = make_form(outdir / 'form.pdf', **form)
        assert ink(rasterize(path, outdir)) > 100

    @pytest.mark.parametrize('rotation', [90, 180, 270])
    def test_rotated(self, outdir, rotation):
        path = make_form(outdir / 'form.pdf', kind='Btn')
        upright = rasterize(path, outdir)
        # rasterize_pdf_page() measures rotation counterclockwise, as PIL does
        rotated = rasterize(path, outdir, rotation=rotation).rotate(
            -rotation, expand=True
        )
        assert rotated.size == upright.size
        assert ink(rotated) >= 0.9 * ink(upright) > 100

    def test_field_outside_cropbox(self, outdir):
        path = make_form(outdir / 'form.pdf', kind='Btn', cropbox=(10, 130, 290, 190))
        image = rasterize(path, outdir)
        assert image.size == PAGE
        assert ink(image) > 100

    def test_offset_mediabox(self, outdir):
        path = make_form(outdir / 'form.pdf', kind='Btn', mediabox=(-50, 20, 250, 220))
        assert ink(rasterize(path, outdir), (68, 105, 103, 142)) > 100

    def test_xfa_is_quiet(self, outdir, caplog):
        path = make_form(outdir / 'form.pdf', xfa=True)
        with caplog.at_level(logging.WARNING):
            assert ink(rasterize(path, outdir)) > 100
        assert 'XFA' not in caplog.text

    def test_init_failure_still_renders_page(self, outdir, monkeypatch, caplog):
        def fail(self, config=None):
            raise pdfium.PdfiumError('no form environment')

        monkeypatch.setattr(pdfium.PdfDocument, 'init_forms', fail)
        image = rasterize(make_form(outdir / 'form.pdf'), outdir)
        assert ink(image, (0, 0, 300, 60)) > 20
        assert 'form' in caplog.text


@pytest.mark.parametrize('rasterizer', ['auto', 'ghostscript'])
@pytest.mark.parametrize(
    'form',
    [
        dict(),
        dict(kind='Btn'),
        dict(drawn='', need=True),
        dict(drawn='I', need=True),
        dict(drawn='I', need=True, inherit=True),
    ],
    ids=['text', 'checkbox', 'empty-need', 'stale-need', 'stale-inherited'],
)
def test_force_ocr_keeps_values(outdir, outpdf, form, rasterizer):
    path = make_form(outdir / 'form.pdf', **form)
    check_ocrmypdf(path, outpdf, *NOOP, '--force-ocr', '--rasterizer', rasterizer)
    assert ink(render_plain(outpdf)) > 100


@pytest.mark.parametrize(
    'form, expected',
    [
        (dict(drawn='', need=True), VALUE),
        (dict(drawn='OLD', need=True), VALUE),
        (dict(drawn='OLD', need=True, inherit=True), VALUE),
        (dict(drawn='OLD', need=True, kind='Ch', ff=COMBO), VALUE),
        (dict(drawn=None, need=True), VALUE),
        (dict(drawn='OLD', value='café', need=True), 'café'),
        # Without NeedAppearances, the drawn appearance is authoritative
        (dict(drawn='OLD'), 'OLD'),
    ],
)
def test_pdfa_shows_current_value(outdir, outpdf, form, expected):
    path = make_form(outdir / 'form.pdf', **form)
    check_ocrmypdf(path, outpdf, *NOOP, '--skip-text', '--output-type', 'pdfa')
    text = page_text(outpdf)
    assert expected in text
    assert expected == 'OLD' or 'OLD' not in text


def test_pdfa_masks_password(outdir, outpdf):
    path = make_form(
        outdir / 'form.pdf', drawn='', value='secret', need=True, ff=PASSWORD
    )
    check_ocrmypdf(path, outpdf, *NOOP, '--skip-text', '--output-type', 'pdfa')
    assert 'secret' not in page_text(outpdf)
    assert '******' in page_text(outpdf)


def test_pdfa_multiline(outdir, outpdf):
    path = make_form(
        outdir / 'form.pdf', drawn='', value='one\rtwo', need=True, ff=MULTILINE
    )
    check_ocrmypdf(path, outpdf, *NOOP, '--skip-text', '--output-type', 'pdfa')
    assert page_text(outpdf).split() == ['PAGE', 'one', 'two']


def test_pdfa_keeps_checkbox_artwork(outdir, outpdf):
    path = make_form(outdir / 'form.pdf', kind='Btn', need=True)
    check_ocrmypdf(path, outpdf, *NOOP, '--skip-text', '--output-type', 'pdfa')
    assert ink(render_plain(outpdf)) > 800  # a filled square, not a tick


@pytest.mark.parametrize('output_type', ['auto', 'pdf'])
def test_fillable_output_unchanged(outdir, outpdf, output_type):
    path = make_form(outdir / 'form.pdf', drawn='OLD', need=True)
    check_ocrmypdf(path, outpdf, *NOOP, '--skip-text', '--output-type', output_type)
    with pikepdf.open(outpdf) as pdf:
        assert pdf.Root.AcroForm.NeedAppearances
        assert b'OLD' in pdf.pages[0].Annots[0].AP.N.read_bytes()


def test_pages_not_forced_stay_unchanged(outdir, outpdf):
    """Rebuilding for the rasterizer must not alter pages that are kept."""
    path = make_form(outdir / 'form.pdf', drawn='OLD', need=True)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.add_blank_page(page_size=PAGE)
        pdf.save(path)
    check_ocrmypdf(
        path,
        outpdf,
        *NOOP,
        '--force-ocr',
        '--rasterizer',
        'ghostscript',
        '--pages',
        '2',
        '--output-type',
        'pdf',
    )
    with pikepdf.open(outpdf) as pdf:
        assert b'OLD' in pdf.pages[0].Annots[0].AP.N.read_bytes()


class TestCannotRebuild:
    WARNING = 'may be missing or out of date'

    def run(self, path, outpdf):
        check_ocrmypdf(path, outpdf, *NOOP, '--skip-text', '--output-type', 'pdfa')

    def test_no_pypdfium(self, outdir, outpdf, monkeypatch, caplog):
        path = make_form(outdir / 'form.pdf', need=True)
        monkeypatch.setattr(pypdfium_plugin, 'pdfium', None)
        self.run(path, outpdf)
        assert self.WARNING in caplog.text

    def test_pdfium_error(self, outdir, outpdf, monkeypatch, caplog):
        path = make_form(outdir / 'form.pdf', need=True)

        def fail(*args):
            raise pdfium.PdfiumError('broken')

        monkeypatch.setattr(_forms, '_rebuild_with_pdfium', fail)
        self.run(path, outpdf)
        assert self.WARNING in caplog.text

    def test_nonembedded_cid_font(self, outdir, monkeypatch):
        """Ghostscript would substitute the font, perhaps garbling the value."""
        path = make_form(outdir / 'form.pdf', drawn='OLD', need=True)
        rebuilt = outdir / 'rebuilt.pdf'
        with pikepdf.open(path) as pdf:
            resources = pdf.pages[0].Annots[0].AP.N.Resources
            resources.Font = Dictionary(
                C=Dictionary(
                    Type=Name.Font,
                    Subtype=Name.Type0,
                    DescendantFonts=Array(
                        [
                            Dictionary(
                                Type=Name.Font,
                                Subtype=Name.CIDFontType2,
                                FontDescriptor=Dictionary(Type=Name.FontDescriptor),
                            )
                        ]
                    ),
                )
            )
            pdf.pages[0].Annots[0].AP.N.write(b'NEW')
            pdf.save(rebuilt)
        monkeypatch.setattr(
            _forms, '_rebuild_with_pdfium', lambda *args: rebuilt.read_bytes()
        )
        with pikepdf.open(path, conversion_mode='explicit') as pdf:
            result = _forms.refresh_appearances(path, pdf)
            assert b'OLD' in pdf.pages[0].Annots[0].AP.N.read_bytes()
        assert (result.updated, result.not_updated) == (0, 1)

    def test_no_warning_when_rebuilt(self, outdir, outpdf, caplog):
        self.run(make_form(outdir / 'form.pdf', drawn='OLD', need=True), outpdf)
        assert self.WARNING not in caplog.text

    def test_no_warning_for_checkbox(self, outdir, outpdf, caplog):
        self.run(make_form(outdir / 'form.pdf', kind='Btn', need=True), outpdf)
        assert self.WARNING not in caplog.text

    def test_no_warning_when_not_needed(self, outdir, outpdf, monkeypatch, caplog):
        path = make_form(outdir / 'form.pdf')
        monkeypatch.setattr(pypdfium_plugin, 'pdfium', None)
        self.run(path, outpdf)
        assert self.WARNING not in caplog.text


@pytest.mark.parametrize('wrong', [Name.Bogus, Array([]), 42, String('x')])
@pytest.mark.parametrize('where', ['AcroForm', 'Annots', 'annot', 'AP'])
def test_malformed_form(outdir, wrong, where):
    path = make_form(outdir / 'form.pdf', need=True)
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        if where == 'AcroForm':
            pdf.Root.AcroForm = wrong
        elif where == 'Annots':
            pdf.pages[0].obj.Annots = wrong
        elif where == 'annot':
            pdf.pages[0].obj.Annots = Array([wrong])
        else:
            pdf.pages[0].obj.Annots[0].AP = wrong
        pdf.save(path)
    with pikepdf.open(path, conversion_mode='explicit') as pdf:
        _forms.refresh_appearances(path, pdf)
