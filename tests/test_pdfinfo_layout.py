# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-FileCopyrightText: 2026 Aschenbath
# SPDX-License-Identifier: MPL-2.0

"""Tests for ocrmypdf.pdfinfo.layout, our pdfminer.six layout analysis."""

from __future__ import annotations

import io
import logging
import threading
from importlib.resources import as_file, files
from unittest.mock import patch

import pikepdf
import pytest
from fpdf import FPDF
from pdfminer.encodingdb import EncodingDB
from pdfminer.layout import LTChar, LTPage
from pdfminer.pdfcolor import PREDEFINED_COLORSPACE
from pdfminer.pdfdocument import PDFTextExtractionNotAllowed
from pdfminer.pdfexceptions import PDFTypeError
from pdfminer.pdffont import PDFFont, PDFUnicodeNotDefined
from pdfminer.pdfinterp import PDFGraphicState, PDFTextState
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import PDFStream
from pdfminer.psexceptions import PSSyntaxError
from pdfminer.psparser import LIT
from pikepdf import Dictionary, Name

from ocrmypdf._concurrent import SerialExecutor
from ocrmypdf.builtin_plugins.concurrency import StandardExecutor
from ocrmypdf.exceptions import EncryptedPdfError, InputFileError
from ocrmypdf.pdfinfo import PdfInfo, _worker
from ocrmypdf.pdfinfo._symbol_encodings import (
    BUILTIN_ENCODINGS,
    glyph_to_unicode,
    glyph_width,
)
from ocrmypdf.pdfinfo.layout import (
    LayoutResourceManager,
    LTStateAwareChar,
    PdfMinerState,
    _is_undefined_char,
    get_page_analysis,
    get_text_boxes,
)

UNDEFINED = '�'


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('(cid:1)', True),
        ('(cid:1234)', True),
        ('(cid:)', True),  # we do not check the contents
        ('(cid:1', False),  # no closing parenthesis
        ('cid:1)', False),  # no opening marker
        ('A', False),
        ('', False),
        ('(cid:1) ', False),  # trailing text means it is a real string
    ],
)
def test_is_undefined_char(text, expected):
    assert _is_undefined_char(text) is expected


def make_char(text: str, fontname: str = 'Foo', rendermode: int = 0):
    """Construct an LTStateAwareChar the way TextPositionTracker.render_char does."""
    font = PDFFont(
        descriptor={'FontName': fontname, 'Ascent': 800, 'Descent': -200}, widths={}
    )
    textstate = PDFTextState()
    textstate.render = rendermode
    return LTStateAwareChar(
        (1, 0, 0, 1, 0, 0),
        font,
        10.0,
        100.0,
        0.0,
        text,
        1.0,
        (None, 0.5),
        PREDEFINED_COLORSPACE['DeviceGray'],
        PDFGraphicState(),
        textstate,
    )


def test_get_text_replaces_undefined_char():
    assert make_char('(cid:42)').get_text() == UNDEFINED


def test_get_text_passes_through_defined_char():
    assert make_char('A').get_text() == 'A'


def test_repr_shows_rendermode_and_resolved_text():
    text = repr(make_char('(cid:42)', fontname='Bar', rendermode=3))
    assert 'rendermode=3' in text
    assert "font='Bar'" in text
    assert repr(UNDEFINED) in text


def test_rendermode_is_captured_from_textstate():
    assert make_char('A', rendermode=3).rendermode == 3


@pytest.mark.parametrize(
    ('text1', 'font1', 'mode1', 'text2', 'font2', 'mode2', 'compatible'),
    [
        # Both Unicode-mapped: only the render mode matters
        ('A', 'Foo', 0, 'B', 'Bar', 0, True),
        ('A', 'Foo', 0, 'B', 'Foo', 3, False),
        # Undefined characters may only join text from the same font
        ('(cid:1)', 'Foo', 0, '(cid:2)', 'Foo', 0, True),
        ('(cid:1)', 'Foo', 0, '(cid:2)', 'Bar', 0, False),
        ('(cid:1)', 'Foo', 0, '(cid:2)', 'Foo', 3, False),
        # One undefined character is enough to require the same font
        ('(cid:1)', 'Foo', 0, 'B', 'Bar', 0, False),
        ('A', 'Foo', 0, '(cid:2)', 'Foo', 0, True),
    ],
)
def test_is_compatible(text1, font1, mode1, text2, font2, mode2, compatible):
    char1 = make_char(text1, fontname=font1, rendermode=mode1)
    char2 = make_char(text2, fontname=font2, rendermode=mode2)
    assert char1.is_compatible(char2) is compatible


def test_is_compatible_rejects_plain_ltchar():
    """A character without a tracked render mode cannot be merged."""
    font = PDFFont(descriptor={'FontName': 'Foo'}, widths={})
    plain = LTChar(
        (1, 0, 0, 1, 0, 0),
        font,
        10.0,
        100.0,
        0.0,
        'A',
        1.0,
        (None, 0.5),
        PREDEFINED_COLORSPACE['DeviceGray'],
        PDFGraphicState(),
    )
    assert make_char('A').is_compatible(plain) is False


def make_font_pdf(path, font, *, content=None, creator=None, in_form=False):
    """Write a one page PDF that shows text with a font given as a function of pdf."""
    content = content or b'BT /F 10 Tf 20 100 Td (Hello) Tj ET'
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    resources = Dictionary(Font=Dictionary(F=pdf.make_indirect(font(pdf))))
    if in_form:
        form = pdf.make_stream(
            content,
            Type=Name.XObject,
            Subtype=Name.Form,
            BBox=[0, 0, 200, 200],
            Resources=resources,
        )
        page.Resources = Dictionary(XObject=Dictionary(X=form))
        page.Contents = pdf.make_stream(b'/X Do')
    else:
        page.Resources = resources
        page.Contents = pdf.make_stream(content)
    if creator:
        pdf.docinfo[Name.Creator] = creator
    pdf.save(path)
    return path


def bare_helvetica(pdf):
    return Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)


def symbolic_truetype(pdf):
    """Return an embedded, symbolic TrueType font with no encoding."""
    return Dictionary(
        Type=Name.Font,
        Subtype=Name.TrueType,
        BaseFont=Name('/ABCDEF+Foo'),
        FirstChar=0,
        LastChar=255,
        Widths=[500] * 256,
        FontDescriptor=Dictionary(
            Type=Name.FontDescriptor,
            FontName=Name('/ABCDEF+Foo'),
            Flags=4,
            FontBBox=[0, 0, 1000, 1000],
            FontFile2=pdf.make_stream(b''),
        ),
    )


def type3_font(bbox):
    def build(pdf):
        glyph = pdf.make_stream(b'40 0 4 -39 34 1 d1 4 -39 30 40 re f')
        return Dictionary(
            Type=Name.Font,
            Subtype=Name.Type3,
            FontBBox=bbox,
            FontMatrix=[1 / 83, 0, 0, -1 / 83, 0, 0],
            FirstChar=0,
            LastChar=255,
            Widths=[40] * 256,
            CharProcs=Dictionary({'/g258': glyph}),
            Encoding=Dictionary(
                Type=Name.Encoding, Differences=[ord('H'), Name('/g258')]
            ),
        )

    return build


def get_boxes(path):
    return PdfInfo(path, detailed_analysis=True, max_workers=1)[0]._textboxes


@pytest.mark.parametrize('in_form', [False, True])
def test_bare_standard_font_is_normal_text(tmp_path, in_form):
    """A standard font with no /Encoding is readable and has nonzero width."""
    pdf = make_font_pdf(tmp_path / 'a.pdf', bare_helvetica, in_form=in_form)
    (box,) = get_boxes(pdf)
    assert not box.is_corrupt
    # H, e, l, l, o in Helvetica
    assert box.bbox[2] - box.bbox[0] == pytest.approx(
        (722 + 556 + 222 + 222 + 556) / 100
    )


@pytest.mark.parametrize('in_form', [False, True])
def test_embedded_font_with_unread_encoding_is_corrupt(tmp_path, in_form):
    pdf = make_font_pdf(tmp_path / 'a.pdf', symbolic_truetype, in_form=in_form)
    (box,) = get_boxes(pdf)
    assert box.is_corrupt


@pytest.mark.parametrize('creator', [None, 'PScript5.dll Version 5.2.2'])
@pytest.mark.parametrize('bbox', [[0, 0, 1, -1], [-5, -18, 80, 70]])
def test_type3_box_has_font_size_height(tmp_path, bbox, creator):
    """A placeholder FontBBox must not shrink or displace Type 3 text."""
    pdf = make_font_pdf(
        tmp_path / 'a.pdf',
        type3_font(bbox),
        creator=creator,
        content=b'BT /F 10 Tf 20 100 Td (HH) Tj ET',
    )
    (box,) = get_boxes(pdf)
    x0, y0, x1, y1 = box.bbox
    assert y1 - y0 == pytest.approx(10)
    assert y0 == pytest.approx(100, abs=3)
    assert x1 - x0 == pytest.approx(2 * 10 * 40 / 83, abs=0.01)


@pytest.mark.parametrize('copy_both_bounds', [True, False])
def test_redo_mask_uses_typographic_descent(tmp_path, copy_both_bounds):
    """A font-wide bounding box is not the descent of an ordinary line (#1038)."""
    doc = FPDF(unit='pt', format=(200, 200))
    with as_file(files('ocrmypdf.data') / 'NotoSans-Regular.ttf') as font_path:
        doc.add_font('Noto', fname=font_path)
        doc.add_page()
        doc.set_font('Noto', size=10)
        doc.text(20, 100, 'Test')
        data = doc.output()

    with pikepdf.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        descriptor = page.Resources.Font.F1.DescendantFonts[0].FontDescriptor
        descent = descriptor.Descent
        # The producer in #1038 copied the extreme glyph bounds into both fields.
        descriptor.Descent = descriptor.FontBBox[1]
        if copy_both_bounds:
            descriptor.Ascent = descriptor.FontBBox[3]
        else:
            # A matching lower bound alone is not enough to override the PDF.
            descent = descriptor.Descent
        pdf.save(tmp_path / 'bad_metrics.pdf')

    (box,) = get_boxes(tmp_path / 'bad_metrics.pdf')
    assert box.is_visible
    y0 = 100 + 10 * descent / 1000
    assert box.bbox[1::2] == pytest.approx((y0, y0 + 10))


class TestLayoutResourceManager:
    DESCRIPTOR = {'FontName': LIT('Foo'), 'FontBBox': [0, 0, 1000, 1000]}

    def font(self, subtype, basefont='Foo', flags=None, **kwargs):
        descriptor = dict(self.DESCRIPTOR, Flags=flags or 0)
        for key in [k for k in kwargs if k.startswith('FontFile')]:
            descriptor[key] = kwargs.pop(key)
        spec = {
            'Type': LIT('Font'),
            'Subtype': LIT(subtype),
            'BaseFont': LIT(basefont),
            'FontDescriptor': descriptor,
            **kwargs,
        }
        if subtype == 'Type3':
            spec.update(FontBBox=[0, 0, 1, 1], FontMatrix=[1, 0, 0, 1, 0, 0])
        return LayoutResourceManager().get_font(None, spec)

    @pytest.mark.parametrize(
        'subtype, kwargs, mapped',
        [
            ('Type1', dict(basefont='Helvetica'), True),
            ('TrueType', dict(basefont='Arial'), True),
            ('Type1', dict(flags=32), True),
            ('MMType1', dict(flags=32), True),
            # Symbolic, contradictory or missing flags
            ('Type1', dict(flags=4), False),
            ('Type1', dict(flags=4 | 32), False),
            ('Type1', dict(), False),
            # TrueType with no encoding selects glyphs without using names
            ('TrueType', dict(flags=32), False),
            ('TrueType', dict(flags=4, FontFile2=PDFStream({}, b'')), False),
            # Built-in encoding in a font program that pdfminer does not read
            ('Type1', dict(flags=32, FontFile3=PDFStream({}, b'')), False),
            ('Type3', dict(), False),
            # Type 1 font programs are read by pdfminer
            (
                'Type1',
                dict(
                    flags=4,
                    FontFile=PDFStream({'Length1': 14}, b'dup 65 /A put '),
                ),
                True,
            ),
            # Any encoding is trusted
            ('TrueType', dict(flags=4, Encoding=LIT('WinAnsiEncoding')), True),
            ('Type3', dict(Encoding=LIT('WinAnsiEncoding')), True),
        ],
    )
    def test_unicode_mapping(self, subtype, kwargs, mapped):
        font = self.font(subtype, **kwargs)
        if mapped:
            assert font.to_unichr(65) == 'A'
        else:
            with pytest.raises(PDFUnicodeNotDefined):
                font.to_unichr(65)

    def test_to_unicode_is_trusted(self):
        cmap = b'1 beginbfchar <41> <0042> endbfchar'
        font = self.font('TrueType', flags=4, ToUnicode=PDFStream({}, cmap))
        assert font.to_unichr(65) == 'B'

    def test_does_not_modify_shared_tables(self):
        std = dict(EncodingDB.std2unicode)
        win = dict(EncodingDB.win2unicode)
        self.font('Type1')
        self.font('TrueType')
        assert EncodingDB.std2unicode == std
        assert EncodingDB.win2unicode == win

    def test_caches_by_object_id(self):
        rman = LayoutResourceManager()
        spec = {'Subtype': LIT('Type1'), 'BaseFont': LIT('Helvetica')}
        assert rman.get_font(1, spec) is rman.get_font(1, spec)
        assert rman.get_font(1, spec) is not rman.get_font(2, spec)

    def test_type0_font(self):
        descendant = {
            'Subtype': LIT('CIDFontType2'),
            'BaseFont': LIT('Foo'),
            'FontDescriptor': self.DESCRIPTOR,
        }
        spec = {
            'Subtype': LIT('Type0'),
            'Encoding': LIT('Identity-H'),
            'DescendantFonts': [descendant],
        }
        assert LayoutResourceManager().get_font(1, spec).is_multibyte()


class TestSymbolicStandardFonts:
    SHOW = b'BT /F 10 Tf 20 100 Td <%s> Tj ET'

    @staticmethod
    def font(basefont, **kwargs):
        def build(pdf):
            return Dictionary(
                Type=Name.Font,
                Subtype=Name.Type1,
                BaseFont=Name('/' + basefont),
                **{
                    key: value(pdf) if callable(value) else value
                    for key, value in kwargs.items()
                },
            )

        return build

    @pytest.mark.parametrize('fontname', ['Symbol', 'ZapfDingbats'])
    def test_tables_match_reportlab(self, fontname):
        fontdata = pytest.importorskip('reportlab.pdfbase._fontdata')
        expected = fontdata.encodings[f'{fontname}Encoding']
        actual = BUILTIN_ENCODINGS[fontname]
        assert dict(actual) == {c: name for c, name in enumerate(expected) if name}
        for glyph in actual.values():
            width = fontdata.widthsByFontGlyph[fontname][glyph]
            assert glyph_width(fontname, glyph) == width
            assert glyph_to_unicode(fontname, glyph)

    def test_dingbat_characters_match_fonttools(self):
        agl = pytest.importorskip('fontTools.agl')
        for glyph in BUILTIN_ENCODINGS['ZapfDingbats'].values():
            assert glyph_to_unicode('ZapfDingbats', glyph) == agl.toUnicode(
                glyph, isZapfDingbats=True
            )

    @pytest.mark.parametrize(
        'fontname, kwargs, codes, text, width',
        [
            ('ZapfDingbats', {}, b'34', '\u2714', 846),
            ('Symbol', {}, b'6162', '\u03b1\u03b2', 631 + 549),
            # ToUnicode decides the text, but must not cost us the widths
            (
                'ZapfDingbats',
                {
                    'ToUnicode': lambda pdf: pdf.make_stream(
                        b'1 beginbfchar <34> <0078> endbfchar'
                    )
                },
                b'34',
                'x',
                846,
            ),
            # Differences apply on top of the built-in encoding
            (
                'ZapfDingbats',
                {'Encoding': Dictionary(Differences=[0x41, Name.a20])},
                b'4134',
                '\u2714\u2714',
                846 * 2,
            ),
        ],
    )
    def test_text_and_width(self, tmp_path, fontname, kwargs, codes, text, width):
        pdf = make_font_pdf(
            tmp_path / 'a.pdf', self.font(fontname, **kwargs), content=self.SHOW % codes
        )
        with PdfMinerState(pdf, pscript5_mode=False) as state:
            page = state.get_page_analysis(0)
        (box,) = get_text_boxes(page)
        assert box.get_text().strip() == text
        assert box.width == pytest.approx(width / 100)
        (info,) = get_boxes(pdf)
        assert not info.is_corrupt

    def test_unknown_glyph_in_differences_is_not_mapped(self):
        spec = {
            'Subtype': LIT('Type1'),
            'BaseFont': LIT('ZapfDingbats'),
            'Encoding': {'Differences': [0x41, LIT('nonesuch'), 0x34, LIT('a99999')]},
        }
        font = LayoutResourceManager().get_font(None, spec)
        for code in (0x41, 0x34):
            with pytest.raises(PDFUnicodeNotDefined):
                font.to_unichr(code)

    def test_explicit_base_encoding_is_left_alone(self):
        spec = {
            'Subtype': LIT('Type1'),
            'BaseFont': LIT('Symbol'),
            'Encoding': LIT('WinAnsiEncoding'),
        }
        assert LayoutResourceManager().get_font(None, spec).to_unichr(0x61) == 'a'

    def test_embedded_font_is_corrupt_but_has_width(self, tmp_path):
        font = self.font(
            'Symbol',
            FirstChar=0x61,
            LastChar=0x62,
            Widths=[700, 800],
            FontDescriptor=lambda pdf: Dictionary(
                FontName=Name.Symbol, Flags=4, FontFile3=pdf.make_stream(b'')
            ),
        )
        pdf = make_font_pdf(tmp_path / 'a.pdf', font, content=self.SHOW % b'6162')
        (box,) = get_boxes(pdf)
        assert box.is_corrupt
        assert box.bbox[2] - box.bbox[0] == pytest.approx(15)


class TestPdfMinerState:
    def test_analyzes_a_page(self, resources):
        with PdfMinerState(resources / 'link.pdf', pscript5_mode=False) as state:
            page = state.get_page_analysis(0)
        assert isinstance(page, LTPage)
        assert list(get_text_boxes(page)), "should find text on this page"

    def test_pages_are_cached(self, resources):
        with PdfMinerState(resources / 'multipage.pdf', pscript5_mode=False) as state:
            state.get_page_analysis(1)
            assert len(state.page_cache) == 2
            state.get_page_analysis(0)
            assert len(state.page_cache) == 2, "should reuse the cached page"

    def test_page_past_end_of_file(self, resources):
        with (
            PdfMinerState(resources / 'trivial.pdf', pscript5_mode=False) as state,
            pytest.raises(InputFileError, match='did not find page 5'),
        ):
            state.get_page_analysis(5)

    def test_unusable_page_in_cache(self, resources):
        """A page that pdfminer produced but cannot interpret is an input error."""
        with PdfMinerState(resources / 'trivial.pdf', pscript5_mode=False) as state:
            state.page_cache.append(None)
            with pytest.raises(InputFileError, match='could not process page 0'):
                state.get_page_analysis(0)

    def test_exit_closes_file(self, resources):
        state = PdfMinerState(resources / 'trivial.pdf', pscript5_mode=False)
        with state:
            assert state.file is not None
        assert state.file.closed

    @pytest.mark.parametrize('exc', [ValueError, KeyboardInterrupt, AssertionError])
    def test_exceptions_propagate_and_file_is_closed(self, resources, exc):
        state = PdfMinerState(resources / 'trivial.pdf')
        with pytest.raises(exc), state:
            raise exc()
        assert state.file.closed

    @pytest.mark.parametrize('exc', [ValueError, KeyboardInterrupt])
    def test_exceptions_propagate_from_pdfinfo(self, resources, exc):
        with (
            patch.object(PdfMinerState, 'get_page_analysis', side_effect=exc),
            pytest.raises(exc),
        ):
            PdfInfo(resources / 'link.pdf', detailed_analysis=True, max_workers=1)

    @pytest.mark.parametrize(
        'exc, expected',
        [
            (PSSyntaxError, InputFileError),
            (PDFTypeError, InputFileError),
            (PDFTextExtractionNotAllowed, EncryptedPdfError),
        ],
    )
    @pytest.mark.parametrize(
        'target', ['PDFPage.create_pages', 'PDFPageInterpreter.process_page']
    )
    def test_pdfminer_errors_are_translated(self, resources, target, exc, expected):
        target = {
            'PDFPage.create_pages': 'pdfminer.pdfpage.PDFPage.create_pages',
            'PDFPageInterpreter.process_page': (
                'pdfminer.pdfinterp.PDFPageInterpreter.process_page'
            ),
        }[target]
        with (
            PdfMinerState(resources / 'link.pdf') as state,
            patch(target, side_effect=exc('bad')),
            pytest.raises(expected),
        ):
            state.get_page_analysis(0)


class TestWorkers:
    N_PAGES = 12

    @pytest.fixture
    def many_pages(self, tmp_path):
        pdf = pikepdf.new()
        font = pdf.make_indirect(bare_helvetica(pdf))
        for n in range(self.N_PAGES):
            page = pdf.add_blank_page(page_size=(200, 200))
            page.Resources = Dictionary(Font=Dictionary(F=font))
            # Each page has text in a different position
            page.Contents = pdf.make_stream(
                b'BT /F 10 Tf 20 %d Td (Hello) Tj ET' % (10 + 10 * n)
            )
        pdf.save(tmp_path / 'many.pdf')
        return tmp_path / 'many.pdf'

    @pytest.mark.parametrize(
        'executor, use_threads',
        [
            (SerialExecutor(), True),
            (SerialExecutor(), False),
            (StandardExecutor(), True),
            (StandardExecutor(), False),
        ],
    )
    def test_detailed_analysis(self, many_pages, executor, use_threads):
        info = PdfInfo(
            many_pages,
            detailed_analysis=True,
            max_workers=3,
            use_threads=use_threads,
            executor=executor,
        )
        bottoms = [page._textboxes[0].bbox[1] for page in info.pages]
        steps = [b - a for a, b in zip(bottoms, bottoms[1:], strict=False)]
        assert steps == pytest.approx([10] * (self.N_PAGES - 1))

    def test_worker_opens_file_once(self, many_pages, monkeypatch):
        """Reopening the file for each page would take quadratic time."""
        opened = []
        original = PdfMinerState.__enter__

        def enter(self):
            opened.append(self)
            return original(self)

        monkeypatch.setattr(PdfMinerState, '__enter__', enter)
        monkeypatch.setattr(_worker, 'worker_pdf', None)
        monkeypatch.setattr(_worker.atexit, 'register', lambda *args: None)
        monkeypatch.setattr(_worker, 'worker_local', threading.local())
        _worker._pdf_pageinfo_sync_init(
            None, many_pages, logging.getLogger('pdfminer').level, True
        )
        try:
            for n in range(self.N_PAGES):
                page = _worker._pdf_pageinfo_sync(
                    n, None, many_pages, range(self.N_PAGES), True, None
                )
                assert page._textboxes
        finally:
            _worker.worker_pdf.close()
            _worker.worker_local.miner_state.__exit__(None, None, None)
        assert len(opened) == 1


class TestDeprecatedGetPageAnalysis:
    def test_analyzes_a_page(self, resources):
        with pytest.warns(DeprecationWarning, match='PdfMinerState'):
            page = get_page_analysis(resources / 'link.pdf', 0, False)
        assert isinstance(page, LTPage)
        assert list(get_text_boxes(page)), "should find text on this page"

    def test_page_past_end_of_file(self, resources):
        with (
            pytest.warns(DeprecationWarning),
            pytest.raises(InputFileError, match='could not process page 5'),
        ):
            get_page_analysis(resources / 'trivial.pdf', 5, False)

    def test_encrypted_file(self, resources):
        """Refusal by pdfminer to extract text means the file is encrypted."""
        with (
            patch.object(
                PDFPage, 'get_pages', side_effect=PDFTextExtractionNotAllowed()
            ),
            pytest.warns(DeprecationWarning),
            pytest.raises(EncryptedPdfError),
        ):
            get_page_analysis(resources / 'trivial.pdf', 0, False)

    @pytest.mark.parametrize('pscript5_mode', [False, True])
    def test_pscript5_mode_is_accepted(self, resources, pscript5_mode):
        with pytest.warns(DeprecationWarning):
            page = get_page_analysis(resources / 'link.pdf', 0, pscript5_mode)
        assert isinstance(page, LTPage)


class TestSimplifyTextboxesMixedLines:
    """Ensure simplify_textboxes inspects every line and character in a textbox."""

    @staticmethod
    def _make_pdf(tmp_path, content: bytes, extra_fonts: dict | None = None):
        path = tmp_path / 'mixed.pdf'
        with pikepdf.new() as pdf:
            page = pdf.add_blank_page(page_size=(400, 400))
            fonts = Dictionary(
                F1=Dictionary(
                    Type=Name.Font,
                    Subtype=Name.Type1,
                    BaseFont=Name.Helvetica,
                )
            )
            if extra_fonts:
                for name, build in extra_fonts.items():
                    fonts[name] = build(pdf)
            page.Resources = Dictionary(Font=fonts)
            page.Contents = pikepdf.Stream(pdf, content)
            pdf.save(path)
        return path

    @staticmethod
    def _unmapped_type3(pdf):
        return Dictionary(
            Type=Name.Font,
            Subtype=Name.Type3,
            FontBBox=[0, 0, 1000, 1000],
            FontMatrix=[0.001, 0, 0, 0.001, 0, 0],
            FirstChar=65,
            LastChar=65,
            Widths=[500],
            CharProcs=Dictionary(
                g1=pikepdf.Stream(pdf, b'500 0 0 0 400 700 d1 0 0 400 700 re f')
            ),
            Resources=Dictionary(),
        )

    @staticmethod
    def _partial_tounicode_cid(pdf):
        cmap = (
            b'/CIDInit /ProcSet findresource begin\n'
            b'12 dict begin\n'
            b'begincmap\n'
            b'/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n'
            b'/CMapName /Adobe-Identity-UCS def\n'
            b'/CMapType 2 def\n'
            b'1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n'
            b'1 beginbfchar\n<0001> <0041>\nendbfchar\n'
            b'endcmap\n'
            b'CMapName currentdict /CMap defineresource pop\n'
            b'end\nend\n'
        )
        descriptor = Dictionary(
            Type=Name.FontDescriptor,
            FontName=Name('/PartialCID'),
            Flags=4,
            FontBBox=[0, 0, 1000, 1000],
            ItalicAngle=0,
            Ascent=800,
            Descent=-200,
            CapHeight=700,
            StemV=80,
        )
        cidfont = Dictionary(
            Type=Name.Font,
            Subtype=Name.CIDFontType2,
            BaseFont=Name('/PartialCID'),
            CIDSystemInfo=Dictionary(
                Registry='Adobe', Ordering='Identity', Supplement=0
            ),
            FontDescriptor=descriptor,
            DW=500,
        )
        return Dictionary(
            Type=Name.Font,
            Subtype=Name.Type0,
            BaseFont=Name('/PartialCID'),
            Encoding=Name('/Identity-H'),
            DescendantFonts=pikepdf.Array([cidfont]),
            ToUnicode=pdf.make_stream(cmap),
        )

    @pytest.mark.parametrize(
        ('first_tr', 'second_tr', 'visible_y'),
        [
            (3, 0, 186),  # invisible OCR line above visible text
            (0, 3, 200),  # visible text above invisible OCR line
        ],
    )
    def test_mixed_visibility_in_same_textbox(
        self, tmp_path, first_tr, second_tr, visible_y
    ):
        pdf_path = self._make_pdf(
            tmp_path,
            f'BT /F1 12 Tf {first_tr} Tr 50 200 Td (first line) Tj ET\n'
            f'BT /F1 12 Tf {second_tr} Tr 50 186 Td (second line) Tj ET\n'.encode(),
        )
        info = PdfInfo(pdf_path, detailed_analysis=True)[0]
        visible_boxes = list(info.get_textareas(visible=True))
        invisible_boxes = list(info.get_textareas(visible=False))
        assert len(visible_boxes) == 1
        assert len(invisible_boxes) == 1
        assert visible_boxes[0][1] == pytest.approx(visible_y, abs=4)
        assert visible_boxes[0] != invisible_boxes[0]

    def test_corrupt_line_after_normal_line_in_same_textbox(self, tmp_path):
        pdf_path = self._make_pdf(
            tmp_path,
            b'BT /F1 12 Tf 0 Tr 50 200 Td (normal text) Tj ET\n'
            b'BT /F2 12 Tf 0 Tr 50 186 Td (A) Tj ET\n',
            extra_fonts={Name.F2: self._unmapped_type3},
        )
        info = PdfInfo(pdf_path, detailed_analysis=True)[0]
        assert info.has_corrupt_text
        assert len(list(info.get_textareas(corrupt=False))) == 1
        assert len(list(info.get_textareas(corrupt=True))) == 1

    def test_corrupt_char_after_mapped_char_on_same_line(self, tmp_path):
        pdf_path = self._make_pdf(
            tmp_path,
            b'BT /F2 12 Tf 0 Tr 50 200 Td <00010002> Tj ET\n',
            extra_fonts={Name.F2: self._partial_tounicode_cid},
        )
        info = PdfInfo(pdf_path, detailed_analysis=True)[0]
        assert info.has_corrupt_text

    def test_uniform_multiline_textbox_stays_single_box(self, tmp_path):
        pdf_path = self._make_pdf(
            tmp_path,
            b'BT /F1 12 Tf 0 Tr 50 200 Td (first line) Tj ET\n'
            b'BT /F1 12 Tf 0 Tr 50 186 Td (second line) Tj ET\n',
        )
        info = PdfInfo(pdf_path, detailed_analysis=True)[0]
        boxes = list(info.get_textareas(visible=True))
        assert len(boxes) == 1
