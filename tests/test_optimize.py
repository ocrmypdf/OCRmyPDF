# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 Himavanth Karpurapu
# SPDX-FileCopyrightText: 2027 medricz
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import errno
import logging
import random
import zlib
from importlib.resources import files
from io import BytesIO
from os import fspath
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import img2pdf
import pikepdf
import pypdfium2
import pytest
from packaging.version import Version
from pikepdf import Array, Dictionary, Name
from PIL import Image, ImageDraw

from ocrmypdf import optimize as opt
from ocrmypdf._exec import ghostscript, jbig2enc, pngquant
from ocrmypdf._exec.ghostscript import GS_GENERATED_PDFA, rasterize_pdf
from ocrmypdf._options import OcrOptions
from ocrmypdf._pipeline import get_pdf_save_settings
from ocrmypdf.builtin_plugins import optimize as optimize_plugin
from ocrmypdf.builtin_plugins.optimize import OptimizeOptions
from ocrmypdf.cli import get_options_and_plugins
from ocrmypdf.exceptions import MissingDependencyError
from ocrmypdf.helpers import IMG2PDF_KWARGS, Resolution
from ocrmypdf.optimize import PdfImage, extract_image_filter
from ocrmypdf.pluginspec import GhostscriptRasterDevice
from tests.conftest import check_ocrmypdf
from tests.test_ghostscript import _dctdecode_streams

needs_pngquant = pytest.mark.skipif(
    not pngquant.available(), reason="pngquant not installed"
)
needs_jbig2enc = pytest.mark.skipif(
    not jbig2enc.available(), reason="jbig2enc not installed"
)


# pylint:disable=redefined-outer-name


@pytest.fixture(scope="session")
def palette(resources):
    return resources / 'palette.pdf'


@needs_pngquant
@pytest.mark.parametrize('pdf', ['multipage', 'palette'])
def test_basic(multipage, palette, pdf, outpdf):
    infile = multipage if pdf == 'multipage' else palette
    opt.main(infile, outpdf, level=3)

    assert 0.98 * Path(outpdf).stat().st_size <= Path(infile).stat().st_size


@needs_pngquant
def test_mono_not_inverted(resources, outdir):
    infile = resources / '2400dpi.pdf'
    opt.main(infile, outdir / 'out.pdf', level=3)

    rasterize_pdf(
        outdir / 'out.pdf',
        outdir / 'im.png',
        raster_device=GhostscriptRasterDevice.PNGGRAY,
        raster_dpi=Resolution(10, 10),
    )

    with Image.open(fspath(outdir / 'im.png')) as im:
        assert im.getpixel((0, 0)) > 240, "Expected white background"


@needs_pngquant
def test_jpg_png_params(resources, outpdf):
    check_ocrmypdf(
        resources / 'crom.png',
        outpdf,
        '--image-dpi',
        '200',
        '--optimize',
        '3',
        '--jpg-quality',
        '50',
        '--png-quality',
        '20',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )


def test_jpeg_quality_cli_flag_reaches_options(jpeg_scan, outpdf):
    # Regression test for #1723: --jpeg-quality was silently dropped by
    # namespace_to_options() because the argparse dest ('jpeg_quality') did
    # not match the OcrOptions field it was checked against.
    input_ = fspath(jpeg_scan)
    options, _pm = get_options_and_plugins(
        ['--jpeg-quality', '10', input_, fspath(outpdf)]
    )
    assert options.jpeg_quality == 10


def test_jpg_quality_cli_alias_reaches_options(jpeg_scan, outpdf):
    # --jpg-quality is a hidden alias for --jpeg-quality (same argparse dest).
    input_ = fspath(jpeg_scan)
    options, _pm = get_options_and_plugins(
        ['--jpg-quality', '42', input_, fspath(outpdf)]
    )
    assert options.jpeg_quality == 42
    # The old field name is still readable as a deprecated compatibility alias.
    assert options.jpg_quality == 42


class TestGs106JpegWorkaroundScope:
    """The lossy JPEG re-encode workaround must fire only when it is needed.

    Ghostscript 10.6.x truncates JPEG passthrough data, so at -O0/-O1 the
    optimizer re-encodes JPEGs to get intact ones, at the cost of quality. That
    trade is only worth making when an affected Ghostscript actually produced the
    file (#1726).
    """

    @pytest.mark.parametrize(
        ('optimize', 'gs_version', 'gs_ran', 'expected'),
        [
            # -O2+ always re-encodes, for reasons unrelated to Ghostscript
            (2, '10.7.1', False, True),
            (3, '10.5.1', False, True),
            # affected Ghostscript that produced this file: workaround warranted
            (1, '10.6.0', True, True),
            (0, '10.6.0', True, True),
            # affected Ghostscript, but it never touched this file (--output-type
            # pdf, or speculative PDF/A conversion succeeded): pure quality loss
            (1, '10.6.0', False, False),
            # unaffected Ghostscript: nothing to work around either way
            (1, '10.7.1', True, False),
            (1, '10.5.1', True, False),
        ],
    )
    def test_should_optimize_jpeg(self, optimize, gs_version, gs_ran, expected):
        options = OcrOptions(input_file='a.pdf', output_file='b.pdf', optimize=optimize)
        if gs_ran:
            options.extra_attrs[GS_GENERATED_PDFA] = True
        with patch.object(opt.ghostscript, 'version', return_value=Version(gs_version)):
            assert opt._should_optimize_jpeg(options, None) is expected

    @pytest.mark.skipif(
        ghostscript.jpeg_truncation_bug(),
        reason="installed Ghostscript truncates JPEGs, so the workaround applies",
    )
    def test_jpeg_survives_default_optimization(self, resources, outpdf):
        """End-to-end: -O1 must not silently degrade JPEGs on a healthy gs.

        Uses a photographic JPEG that genuinely shrinks when re-encoded at the
        default quality - the optimizer discards a re-encode that came out larger,
        which would mask the regression on an already heavily compressed image.
        """
        source = resources / 'baiona_color.jpg'
        check_ocrmypdf(
            source,
            outpdf,
            '--image-dpi',
            '300',
            '--optimize',
            '1',
            '--output-type',
            'pdfa',
            '--plugin',
            'tests/plugins/tesseract_noop.py',
        )
        # img2pdf embeds the source JPEG losslessly, so it must come out unchanged
        assert _dctdecode_streams(outpdf) == [source.read_bytes()], (
            "-O1 is a lossless optimization level, but the JPEG image was re-encoded"
        )


@needs_jbig2enc
def test_jbig2_lossless(resources, outpdf):
    """Test that JBIG2 lossless encoding works without JBIG2Globals."""
    args = [
        resources / 'ccitt.pdf',
        outpdf,
        '--image-dpi',
        '200',
        '--optimize',
        '3',
        '--jpg-quality',
        '50',
        '--png-quality',
        '20',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
        '--jbig2-threshold',
        '0.7',
    ]

    check_ocrmypdf(*args)

    with pikepdf.open(outpdf) as pdf:
        pim = pikepdf.PdfImage(next(iter(pdf.pages[0].get_images().values())))
        assert pim.filters[0] == '/JBIG2Decode'
        # Lossless JBIG2 has no JBIG2Globals (no shared symbol dictionary)
        assert len(pim.decode_parms) == 0


@needs_pngquant
@needs_jbig2enc
def test_flate_to_jbig2(resources, outdir):
    # This test requires an image that pngquant is capable of converting to
    # to 1bpp - so use an existing 1bpp image, convert up, confirm it can
    # convert down
    with Image.open(fspath(resources / 'typewriter.png')) as im:
        assert im.mode in ('1', 'P')
        im = im.convert('L')
        im.save(fspath(outdir / 'type8.png'))

    check_ocrmypdf(
        outdir / 'type8.png',
        outdir / 'out.pdf',
        '--image-dpi',
        '100',
        '--png-quality',
        '50',
        '--optimize',
        '3',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    with pikepdf.open(outdir / 'out.pdf') as pdf:
        pim = pikepdf.PdfImage(next(iter(pdf.pages[0].get_images().values())))
        assert pim.filters[0] == '/JBIG2Decode'


@needs_pngquant
def test_multiple_pngs(resources, outdir):
    with Path.open(outdir / 'in.pdf', 'wb') as inpdf:
        img2pdf.convert(
            fspath(resources / 'baiona_colormapped.png'),
            fspath(resources / 'baiona_gray.png'),
            outputstream=inpdf,
            **IMG2PDF_KWARGS,
        )

    def mockquant(input_file, output_file, *_args):
        with Image.open(input_file) as im:
            draw = ImageDraw.Draw(im)
            draw.rectangle((0, 0, im.width, im.height), fill=128)
            im.save(output_file)

    with patch('ocrmypdf.optimize.pngquant.quantize') as mock:
        mock.side_effect = mockquant
        check_ocrmypdf(
            outdir / 'in.pdf',
            outdir / 'out.pdf',
            '--optimize',
            '3',
            '--jobs',
            '1',
            '--use-threads',
            '--output-type',
            'pdf',
            '--plugin',
            'tests/plugins/tesseract_noop.py',
        )
        mock.assert_called()

    with (
        pikepdf.open(outdir / 'in.pdf') as inpdf,
        pikepdf.open(outdir / 'out.pdf') as outpdf,
    ):
        for n in range(len(inpdf.pages)):
            inim = next(iter(inpdf.pages[n].get_images().values()))
            outim = next(iter(outpdf.pages[n].get_images().values()))
            assert len(outim.read_raw_bytes()) < len(inim.read_raw_bytes()), n


@pytest.mark.parametrize('level', [2, 3])
def test_optimize_never_makes_an_image_larger(resources, tmp_path, level):
    """Each image must be kept if recompressing it does not make it smaller.

    pngquant leaves the extracted PNG as it is when it cannot improve on it, and
    that PNG may be larger than the image in the PDF. masks.pdf has JPEGs that
    are also deflated, which are smaller in the PDF than when extracted.
    """
    infile, outfile = tmp_path / 'in.pdf', tmp_path / 'out.pdf'
    with pikepdf.new() as pdf:
        for name in ('graph.pdf', 'palette.pdf', 'masks.pdf'):
            with pikepdf.open(resources / name) as source:
                pdf.pages.extend(source.pages)
        pdf.save(infile)

    def quantize_rgb_only(input_file, output_file, *_args):
        with Image.open(input_file) as im:
            if im.mode == 'RGB':
                im.quantize(16).save(output_file)

    with patch.object(pngquant, 'quantize', side_effect=quantize_rgb_only):
        opt.main(infile, outfile, level=level)

    def image_sizes(path):
        with pikepdf.open(path) as pdf:
            return {
                (pageno, name): len(image.read_raw_bytes())
                for pageno, page in enumerate(pdf.pages)
                for name, image in page.get_images().items()
            }

    before, after = image_sizes(infile), image_sizes(outfile)
    assert before.keys() == after.keys()
    assert [key for key in before if after[key] > before[key]] == []
    # One image that grows used to cost the savings on all of the others.
    assert outfile.stat().st_size < 0.95 * infile.stat().st_size


@pytest.mark.parametrize('indexed', [False, True])
def test_color_key_mask_still_matches(tmp_path, indexed):
    """The transparent color of an image must stay transparent.

    A color key mask is a range of sample values. Quantizing renumbers the
    samples, so the mask would make other pixels transparent, or none.
    """
    infile, outfile = tmp_path / 'in.pdf', tmp_path / 'out.pdf'
    palette = b''.join(bytes([n // 2, n // 3, n // 4]) for n in range(255))
    palette += b'\xff\xff\xff'
    im = Image.effect_noise((200, 200), 100).point(lambda v: min(v, 254))
    im.paste(255, (50, 50, 150, 150))
    im.putpalette(palette)
    if indexed:
        color_key = [255, 255]
        colorspace = Array([Name.Indexed, Name.DeviceRGB, 255, palette])
    else:
        im = im.convert('RGB')
        color_key = [255] * 6
        colorspace = Name.DeviceRGB
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(200, 200))
        image = pdf.make_stream(
            im.tobytes(),
            Type=Name.XObject,
            Subtype=Name.Image,
            Width=200,
            Height=200,
            BitsPerComponent=8,
            ColorSpace=colorspace,
            Mask=Array(color_key),
        )
        page.Resources = Dictionary(XObject=Dictionary(Im=image))
        page.Contents = pdf.make_stream(
            b'0 1 0 rg 0 0 200 200 re f q 200 0 0 200 0 0 cm /Im Do Q'
        )
        pdf.save(infile)

    def quantize(input_file, output_file, *_args):
        with Image.open(input_file) as im:
            im.convert('RGB').quantize(16).save(output_file)

    with patch.object(pngquant, 'quantize', side_effect=quantize):
        opt.main(infile, outfile, level=3)

    with pypdfium2.PdfDocument(outfile) as pdf:
        rendered = pdf[0].render().to_pil().convert('RGB')
    assert rendered.getpixel((100, 100)) == (0, 255, 0)
    assert rendered.getpixel((10, 10)) != (0, 255, 0)


def test_optimize_off(resources, outpdf):
    check_ocrmypdf(
        resources / 'trivial.pdf',
        outpdf,
        '--optimize=0',
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )


def type3_font(pdf, glyph):
    """Create a Type 3 font with the letter A, without its own /Resources."""
    return Dictionary(
        Type=Name.Font,
        Subtype=Name.Type3,
        FontBBox=[0, 0, 1000, 1000],
        FontMatrix=[0.001, 0, 0, 0.001, 0, 0],
        FirstChar=65,
        LastChar=65,
        Widths=[600],
        Encoding=Dictionary(Type=Name.Encoding, Differences=[65, Name.a]),
        CharProcs=Dictionary(a=pdf.make_stream(glyph)),
    )


def square_form(pdf):
    return pdf.make_stream(
        b'0 0 500 700 re f', Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 500, 700]
    )


def resource_names(page):
    return {
        category + name
        for category in ('/Font', '/XObject')
        for name in page.Resources.get(category, {}).keys()
    }


@pytest.mark.parametrize(
    ('glyph', 'own_resources', 'kept'),
    [
        (b'600 0 d0 BT /F2 1000 Tf (A) Tj ET', False, {'/Font/F2'}),
        (b'600 0 d0 /X1 Do', False, {'/XObject/X1'}),
        (b'600 0 d0 /X#ff Do', False, {'/XObject/X\udcff'}),  # not UTF-8
        (b'600 0 d0 /X1 Do', True, set()),
        (b'600 0 d0 0 0 500 700 re f', False, set()),
    ],
)
def test_keeps_page_resources_used_by_type3_glyphs(
    tmp_path, glyph, own_resources, kept
):
    """A Type 3 font without /Resources uses those of the page for its glyphs."""
    in_pdf, out_pdf = tmp_path / 'in.pdf', tmp_path / 'out.pdf'
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        form = square_form(pdf)
        type3 = type3_font(pdf, glyph)
        if own_resources:
            type3.Resources = Dictionary(XObject=Dictionary(X1=form))
        helvetica = Dictionary(
            Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica
        )
        xobjects = pikepdf.Object.parse(b'<< /X#ff << >> >>')
        xobjects.X1 = form
        page.Resources = Dictionary(
            Font=Dictionary(F1=type3, F2=helvetica), XObject=xobjects
        )
        page.Contents = pdf.make_stream(b'BT /F1 12 Tf 72 720 Td (A) Tj ET')
        pdf.save(in_pdf)

    opt.main(in_pdf, out_pdf, 1)

    with pikepdf.open(out_pdf) as pdf:
        assert resource_names(pdf.pages[0]) == {'/Font/F1', *kept}


def test_keeps_all_page_resources_if_type3_glyph_is_unreadable(tmp_path):
    """A glyph that can't be read may use anything."""
    in_pdf, out_pdf = tmp_path / 'in.pdf', tmp_path / 'out.pdf'
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page()
        type3 = type3_font(pdf, b'')
        type3.CharProcs.a.write(b'not compressed', filter=Name.FlateDecode)
        page.Resources = Dictionary(
            Font=Dictionary(F1=type3), XObject=Dictionary(X1=square_form(pdf))
        )
        page.Contents = pdf.make_stream(b'BT /F1 12 Tf 72 720 Td (A) Tj ET')
        pdf.save(in_pdf)

    opt.main(in_pdf, out_pdf, 1)

    with pikepdf.open(out_pdf) as pdf:
        assert resource_names(pdf.pages[0]) == {'/Font/F1', '/XObject/X1'}


def test_removes_resources_only_unused_type3_glyphs_name(tmp_path):
    """Only the fonts that a page uses keep its resources."""
    in_pdf, out_pdf = tmp_path / 'in.pdf', tmp_path / 'out.pdf'
    with pikepdf.new() as pdf:
        for _ in range(2):
            pdf.add_blank_page()
        # A form with its own X3
        form = square_form(pdf)
        form.write(b'/X3 Do')
        form.Resources = Dictionary(XObject=Dictionary(X3=square_form(pdf)))
        pdf.pages[0].Resources = Dictionary(
            Font=Dictionary(
                F1=type3_font(pdf, b'600 0 d0 /X1 Do'),
                F2=type3_font(pdf, b'600 0 d0 /X2 Do'),
            ),
            XObject=Dictionary(
                X1=square_form(pdf), X2=square_form(pdf), X3=square_form(pdf), F2=form
            ),
        )
        # F2 is only used as an XObject, but qpdf keeps the font, too
        pdf.pages[0].Contents = pdf.make_stream(
            b'BT /F1 12 Tf 72 720 Td (A) Tj ET /F2 Do'
        )
        # The same name on a page that doesn't use it
        pdf.pages[1].Resources = Dictionary(XObject=Dictionary(X1=square_form(pdf)))
        pdf.save(in_pdf)

    opt.main(in_pdf, out_pdf, 1)

    with pikepdf.open(out_pdf) as pdf:
        names = [resource_names(page) for page in pdf.pages]
    assert names == [
        {'/Font/F1', '/Font/F2', '/XObject/F2', '/XObject/X1'},
        set(),
    ]


def test_group3(resources):
    with pikepdf.open(resources / 'ccitt.pdf') as pdf:
        im = pdf.pages[0].Resources.XObject['/Im1']
        assert opt.extract_image_filter(im, im.objgen[0]) is not None, (
            "Group 4 should be allowed"
        )

        im.DecodeParms['/K'] = 0
        assert opt.extract_image_filter(im, im.objgen[0]) is None, (
            "Group 3 should be disallowed"
        )


def test_find_formx(resources):
    with pikepdf.open(resources / 'formxobject.pdf') as pdf:
        image_xrefs = opt._find_image_xrefs(pdf)
        working, pagenos = image_xrefs.working_xrefs, image_xrefs.pageno_for_xref
        assert len(working) == 1
        xref = next(iter(working))
        assert pagenos[xref] == 0


def test_find_images_in_deeply_nested_form_xobjects(resources, tmp_path):
    """An image is found however deeply its Form XObject is nested."""
    out = tmp_path / 'deep_form.pdf'
    with pikepdf.open(resources / 'formxobject.pdf') as pdf:
        page = pdf.pages[0].obj
        form = page.Resources.XObject.Form1
        for _ in range(20):
            form = pdf.make_stream(
                b'/Fm0 Do',
                Type=Name.XObject,
                Subtype=Name.Form,
                BBox=[0, 0, 612, 792],
                Resources=Dictionary(XObject=Dictionary(Fm0=form)),
            )
        page.Resources.XObject = Dictionary(Fm0=form)
        pdf.save(out)

    with pikepdf.open(out) as pdf:
        image_xrefs = opt._find_image_xrefs(pdf)
    assert len(image_xrefs.working_xrefs) == 1
    assert set(image_xrefs.pageno_for_xref.values()) == {0}


def test_find_formx_circular_reference(resources, tmp_path, caplog):
    """Regression for issue #1321.

    Some PDFs (notably PowerPoint exports) contain Form XObjects that
    reference themselves or each other in a cycle. A recursive search that
    only deduplicates *image* xrefs re-enters every branch of a Form XObject
    cycle until its depth limit fires, producing thousands of "Recursion
    depth exceeded" warnings (and minutes of wall-clock time on real-world
    inputs).
    """
    import logging

    src = resources / 'formxobject.pdf'
    out = tmp_path / 'circular_form.pdf'
    with pikepdf.open(src) as pdf:
        # /Form1 lives at xref 10. Replace its Resources.XObject with three
        # entries that all point back to /Form1 itself, creating a fan-out
        # cycle of branching factor 3.
        form = pdf.pages[0].obj.Resources.XObject.Form1
        form.Resources.XObject = Dictionary({'/Fm0': form, '/Fm1': form, '/Fm2': form})
        pdf.save(out)

    caplog.set_level(logging.WARNING, logger='ocrmypdf.optimize')
    with pikepdf.open(out) as pdf:
        opt._find_image_xrefs(pdf)

    n_warnings = sum(
        1 for r in caplog.records if 'Recursion depth exceeded' in r.getMessage()
    )
    # Without the fix this is in the tens of thousands.
    assert n_warnings == 0, (
        f"Form XObject cycle should be detected without depth-limit warnings; "
        f"got {n_warnings}"
    )


def test_extract_images_traps_errors_as_warning(resources, tmp_path, caplog):
    """Regression for issue #846.

    The optimizer is best-effort: any image it cannot process can simply be
    passed through unchanged. When extraction of an image raises (e.g. an
    exotic colorspace pikepdf cannot transcode), the user should see a concise
    warning that the image was left unchanged, not an alarming traceback
    logged at ERROR level.
    """
    import logging
    from unittest.mock import Mock

    def boom(*, pdf, root, image, xref, options):
        raise NotImplementedError("synthetic extraction failure")

    caplog.set_level(logging.DEBUG, logger='ocrmypdf.optimize')
    with pikepdf.open(resources / 'francais.pdf') as pdf:
        results = list(opt.extract_images(pdf, tmp_path, Mock(), boom))

    # The error is trapped, not propagated, and nothing is extracted.
    assert results == []
    # A friendly warning is emitted...
    assert any(
        r.levelno == logging.WARNING and 'left unchanged' in r.getMessage()
        for r in caplog.records
    )
    # ...and no traceback is logged at ERROR level or above.
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_extract_image_filter_with_pdf_image():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 10
    image.Height = 10
    image.Filter = [Name.FlateDecode, Name.DCTDecode]
    pdf_image = PdfImage(image)
    image.BitsPerComponent = 8
    assert extract_image_filter(image, None) == (
        pdf_image,
        pdf_image.filter_decodeparms[1],
    )


def test_extract_image_filter_with_non_image():
    image = Dictionary()
    image.Subtype = Name.Form
    assert extract_image_filter(image, None) is None


def test_extract_image_filter_with_small_stream_size():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 50
    assert extract_image_filter(image, None) is None


def test_extract_image_filter_with_small_dimensions():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 5
    image.Height = 5
    assert extract_image_filter(image, None) is None


def test_extract_image_filter_with_multiple_compression_filters():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 10
    image.Height = 10
    image.BitsPerComponent = 8
    image.Filter = [Name.ASCII85Decode, Name.FlateDecode, Name.DCTDecode]
    assert extract_image_filter(image, None) is None


def test_extract_image_filter_with_wide_gamut_image():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 10
    image.Height = 10
    image.BitsPerComponent = 16
    image.Filter = Name.FlateDecode
    assert extract_image_filter(image, None) is None


def test_extract_image_filter_with_jpeg2000_image():
    im = Image.new('RGB', (10, 10))
    bio = BytesIO()
    im.save(bio, format='JPEG2000')
    pdf = pikepdf.new()
    stream = pdf.make_stream(
        data=bio.getvalue(),
        Subtype=Name.Image,
        Length=200,
        Width=10,
        Height=10,
        BitsPerComponent=8,
        Filter=Name.JPXDecode,
    )
    assert extract_image_filter(stream, None) is None


def test_extract_image_filter_with_ccitt_group_3_image():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 10
    image.Height = 10
    image.BitsPerComponent = 1
    image.Filter = Name.CCITTFaxDecode
    image.DecodeParms = Array([Dictionary(K=1)])
    assert extract_image_filter(image, None) is None


# Triggers pikepdf bug
# def test_extract_image_filter_with_decode_table():
#     image = Dictionary()
#     image.Subtype = Name.Image
#     image.Length = 200
#     image.Width = 10
#     image.Height = 10
#     image.Filter = Name.FlateDecode
#     image.BitsPerComponent = 8
#     image.ColorSpace = Name.DeviceGray
#     image.Decode = [42, 0]
#     assert extract_image_filter(image, None) is None


def test_extract_image_filter_with_rgb_smask_matte():
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 10
    image.Height = 10
    image.Filter = Name.FlateDecode
    image.BitsPerComponent = 8
    image.ColorSpace = Name.DeviceRGB
    image.SMask = Dictionary(
        Type=Name.Image,
        Subtype=Name.Image,
        Length=200,
        Width=10,
        Height=10,
        Filter=Name.FlateDecode,
        BitsPerComponent=8,
        ColorSpace=Name.DeviceGray,
        Matte=Array([1, 2, 3]),
    )
    assert extract_image_filter(image, None) is None


OPTIMIZE_LOGGER = 'ocrmypdf.builtin_plugins.optimize'


def _plugin_opts(*args):
    options, _pm = get_options_and_plugins([*args, 'a.pdf', 'b.pdf'])
    return options


class TestOptimizeOptionsValidation:
    """Consistency warnings raised while validating the option model."""

    @pytest.mark.parametrize(
        'kwargs',
        [
            {'png_quality': 50},
            {'jpeg_quality': 50},
            {'png_quality': 50, 'jpeg_quality': 50},
        ],
    )
    def test_quality_settings_ignored_at_level_zero(self, caplog, kwargs):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        options = OptimizeOptions(level=0, **kwargs)
        # The settings are retained; the user is merely told they do nothing
        for key, value in kwargs.items():
            assert getattr(options, key) == value
        assert 'will be ignored because --optimize=0' in caplog.text

    def test_no_warning_when_quality_not_set(self, caplog):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        OptimizeOptions(level=0)
        assert caplog.text == ''

    @pytest.mark.parametrize('level', [1, 2, 3])
    def test_no_warning_when_optimization_enabled(self, caplog, level):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        OptimizeOptions(level=level, png_quality=50, jpeg_quality=50)
        assert caplog.text == ''

    @pytest.mark.parametrize('level', [0, 1])
    def test_no_external_program_warnings_below_level_2(self, caplog, level):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        OptimizeOptions(level=level).validate_with_context(
            {'pngquant': False, 'jbig2enc': False}
        )
        assert caplog.text == ''

    @pytest.mark.parametrize('level', [2, 3])
    @pytest.mark.parametrize('pngquant_available', [True, False])
    @pytest.mark.parametrize('jbig2enc_available', [True, False])
    def test_missing_external_programs_warn_at_level_2(
        self, caplog, level, pngquant_available, jbig2enc_available
    ):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        OptimizeOptions(level=level).validate_with_context(
            {'pngquant': pngquant_available, 'jbig2enc': jbig2enc_available}
        )
        assert ('pngquant is not available' in caplog.text) is not pngquant_available
        assert ('jbig2enc is not available' in caplog.text) is not jbig2enc_available

    def test_unknown_program_counts_as_unavailable(self, caplog):
        """An empty availability dict must not be read as 'everything present'."""
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        OptimizeOptions(level=2).validate_with_context({})
        assert 'pngquant is not available' in caplog.text
        assert 'jbig2enc is not available' in caplog.text


class TestCheckOptionsDeprecations:
    def test_jbig2_lossy_is_deprecated(self, caplog):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        optimize_plugin.check_options(_plugin_opts('--jbig2-lossy'))
        assert '--jbig2-lossy option is deprecated' in caplog.text

    def test_jbig2_page_group_size_is_deprecated(self, caplog):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        optimize_plugin.check_options(_plugin_opts('--jbig2-page-group-size', '5'))
        assert '--jbig2-page-group-size option is deprecated' in caplog.text

    def test_no_deprecation_warnings_by_default(self, caplog):
        caplog.set_level(logging.WARNING, logger=OPTIMIZE_LOGGER)
        optimize_plugin.check_options(_plugin_opts())
        assert 'deprecated' not in caplog.text


class TestCheckOptionsExternalPrograms:
    """-O2 needs pngquant; jbig2enc is only recommended."""

    def test_missing_pngquant_is_fatal_at_level_2(self, caplog):
        caplog.set_level(logging.WARNING)
        with (
            patch.object(
                pngquant, 'version', side_effect=FileNotFoundError('pngquant')
            ),
            pytest.raises(MissingDependencyError, match='pngquant'),
        ):
            optimize_plugin.check_options(_plugin_opts('--optimize', '2'))

    def test_missing_jbig2enc_only_warns_at_level_2(self, caplog):
        caplog.set_level(logging.WARNING)
        with (
            patch.object(pngquant, 'version', return_value=Version('3.0')),
            patch.object(jbig2enc, 'version', side_effect=FileNotFoundError('jbig2')),
        ):
            optimize_plugin.check_options(_plugin_opts('--optimize', '2'))
        assert 'not required, so we will proceed' in caplog.text

    @pytest.mark.parametrize('level', ['0', '1'])
    def test_external_programs_not_required_below_level_2(self, level):
        """-O1 uses jbig2enc opportunistically, so do not nag about it."""
        with (
            patch.object(
                pngquant, 'version', side_effect=FileNotFoundError('pngquant')
            ),
            patch.object(jbig2enc, 'version', side_effect=FileNotFoundError('jbig2')),
        ):
            assert (
                optimize_plugin.check_options(_plugin_opts('--optimize', level)) is None
            )


class TestOptimizePdfMessages:
    """The optimize_pdf hook reports what it could not do."""

    @pytest.fixture
    def run_optimize_pdf(self, outdir):
        def _run(optimize_level, *, jbig2=True, pngquant_=True):
            options = _plugin_opts('--optimize', optimize_level, '--output-type', 'pdf')
            context = SimpleNamespace(options=options)
            out = outdir / 'out.pdf'
            with (
                patch.object(
                    optimize_plugin, 'optimize', return_value=out
                ) as optimizer,
                patch.object(jbig2enc, 'available', return_value=jbig2),
                patch.object(pngquant, 'available', return_value=pngquant_),
            ):
                result, messages = optimize_plugin.optimize_pdf(
                    outdir / 'in.pdf',
                    out,
                    context,
                    executor=None,
                    linearize=False,
                )
            assert optimizer.called
            # Save settings must reach the optimizer, not be silently dropped
            save_settings = optimizer.call_args.args[3]
            assert save_settings['linearize'] is False
            return result, messages

        return _run

    def test_optimization_disabled(self, run_optimize_pdf, outdir):
        result, messages = run_optimize_pdf('0', jbig2=False, pngquant_=False)
        assert result == outdir / 'out.pdf'
        assert messages == ["Optimization was disabled."]

    def test_all_optional_dependencies_present(self, run_optimize_pdf):
        _result, messages = run_optimize_pdf('1')
        assert messages == []

    @pytest.mark.parametrize(
        ('jbig2', 'pngquant_', 'expected'),
        [
            (False, True, ['jbig2']),
            (True, False, ['pngquant']),
            (False, False, ['jbig2', 'pngquant']),
        ],
    )
    def test_missing_optional_dependencies_are_reported(
        self, run_optimize_pdf, jbig2, pngquant_, expected
    ):
        _result, messages = run_optimize_pdf('1', jbig2=jbig2, pngquant_=pngquant_)
        assert len(messages) == len(expected)
        for message, program in zip(messages, expected, strict=True):
            assert f"optional dependency '{program}' was not found" in message


@pytest.mark.parametrize(('level', 'enabled'), [(0, False), (1, True), (3, True)])
def test_is_optimization_enabled(level, enabled):
    context = SimpleNamespace(options=_plugin_opts('--optimize', str(level)))
    assert optimize_plugin.is_optimization_enabled(context) is enabled


def _first_flate_predictor_image(pdf: pikepdf.Pdf):
    """Return the first image stored as FlateDecode with a PNG predictor."""
    for page in pdf.pages:
        for _name, image in page.get_images().items():
            decode_parms = image.get(Name.DecodeParms)
            if (
                image.get(Name.Filter) == Name.FlateDecode
                and decode_parms is not None
                and int(decode_parms.get(Name.Predictor, 1)) >= 10
            ):
                return image
    raise AssertionError("no Flate/PNG-predictor image in this PDF")


@pytest.mark.parametrize(
    ('filename', 'colorspace'),
    [('graph.pdf', Name.DeviceRGB), ('3small.pdf', Name.DeviceGray)],
)
def test_png_repackaging_matches_pillow(resources, filename, colorspace):
    """Repackaging must produce the same pixels as decoding with Pillow."""
    with pikepdf.open(resources / filename) as pdf:
        image = _first_flate_predictor_image(pdf)
        assert image.get(Name.ColorSpace) == colorspace
        pdf_image = PdfImage(image)

        png = opt.png_from_flate_predictor(pdf_image, image)
        assert png is not None, "image should be repackageable"
        assert png.startswith(b'\x89PNG\r\n\x1a\n')

        repackaged = Image.open(BytesIO(png))
        expected = pdf_image.as_pil_image()
        assert repackaged.size == expected.size
        assert repackaged.convert('RGB').tobytes() == expected.convert('RGB').tobytes()


def test_png_repackaging_reuses_the_stream_verbatim(resources):
    """The point of repackaging is that the compressed data is not touched."""
    with pikepdf.open(resources / 'graph.pdf') as pdf:
        image = _first_flate_predictor_image(pdf)
        png = opt.png_from_flate_predictor(PdfImage(image), image)
        assert png is not None
        assert bytes(image.read_raw_bytes()) in png


def _synthetic_image(**overrides):
    """Build a minimal Flate/PNG-predictor image dictionary."""
    image = Dictionary()
    image.Subtype = Name.Image
    image.Width = 8
    image.Height = 8
    image.BitsPerComponent = 8
    image.ColorSpace = Name.DeviceRGB
    image.Filter = Name.FlateDecode
    image.DecodeParms = Dictionary(
        Predictor=15, Colors=3, BitsPerComponent=8, Columns=8
    )
    for key, value in overrides.items():
        if value is None:
            del image[f'/{key}']
        else:
            image[f'/{key}'] = value
    return image


@pytest.mark.parametrize(
    ('description', 'overrides'),
    [
        ('no predictor', dict(DecodeParms=Dictionary(Predictor=1, Colors=3))),
        ('no decode parms', dict(DecodeParms=None)),
        ('cascaded filters', dict(Filter=Array([Name.FlateDecode, Name.DCTDecode]))),
        ('unsupported filter', dict(Filter=Name.DCTDecode)),
        ('unsupported colorspace', dict(ColorSpace=Name.DeviceCMYK)),
        (
            'truecolor below 8 bits per component',
            dict(
                BitsPerComponent=4,
                DecodeParms=Dictionary(
                    Predictor=15, Colors=3, BitsPerComponent=4, Columns=8
                ),
            ),
        ),
        (
            'colors disagree with colorspace',
            dict(
                DecodeParms=Dictionary(
                    Predictor=15, Colors=1, BitsPerComponent=8, Columns=8
                )
            ),
        ),
        (
            'columns disagree with width',
            dict(
                DecodeParms=Dictionary(
                    Predictor=15, Colors=3, BitsPerComponent=8, Columns=16
                )
            ),
        ),
        (
            'bits per component disagree',
            dict(
                DecodeParms=Dictionary(
                    Predictor=15, Colors=3, BitsPerComponent=4, Columns=8
                )
            ),
        ),
        ('decode array', dict(Decode=Array([1, 0, 1, 0, 1, 0]))),
    ],
)
def test_png_repackaging_declines(description, overrides):
    """Anything not directly repackageable must fall back to Pillow."""
    image = _synthetic_image(**overrides)
    assert opt.png_from_flate_predictor(PdfImage(image), image) is None, description


def test_optimize_output_unchanged_by_png_repackaging(resources, outdir, monkeypatch):
    """Repackaging must not change what optimization produces."""

    def optimized(use_repackaging: bool) -> list[bytes]:
        if not use_repackaging:
            monkeypatch.setattr(
                opt, 'png_from_flate_predictor', lambda *args, **kwargs: None
            )
        out = outdir / f'{use_repackaging}.pdf'
        opt.main(fspath(resources / 'graph.pdf'), fspath(out), '1')
        with pikepdf.open(out) as pdf:
            return [
                PdfImage(image).as_pil_image().convert('RGB').tobytes()
                for page in pdf.pages
                for _name, image in page.get_images().items()
            ]

    with monkeypatch.context():
        via_pillow = optimized(False)
    via_repackaging = optimized(True)

    assert via_repackaging == via_pillow


def _pdf_with_jpeg(width=64, height=64, mode='RGB'):
    """A one-image PDF whose image is a JPEG, in DeviceRGB unless mode is given."""
    buf = BytesIO()
    Image.new(mode, (width, height), 'red').save(buf, format='JPEG')
    pdf = pikepdf.new()
    image = pikepdf.Stream(pdf, buf.getvalue())
    image.Subtype = Name.Image
    image.Width = width
    image.Height = height
    image.BitsPerComponent = 8
    image.ColorSpace = {
        'L': Name.DeviceGray,
        'RGB': Name.DeviceRGB,
        'CMYK': Name.DeviceCMYK,
    }[mode]
    image.Filter = Name.DCTDecode
    return pdf, image


def _optimize_options(level):
    return SimpleNamespace(
        optimize=level, extra_attrs={}, jpeg_quality=75, png_quality=70
    )


@pytest.mark.parametrize('mode', ['L', 'RGB', 'CMYK'])
@pytest.mark.parametrize('mask', ['SMask', 'Mask'])
def test_jpeg_with_mask_is_extracted_as_jpeg(tmp_path, mode, mask):
    """The mask stays in the PDF, so it must not be applied to the image."""
    pdf, image = _pdf_with_jpeg(mode=mode)
    image[f'/{mask}'] = pikepdf.Stream(
        pdf,
        b'\xff' * 8 * 64,
        Subtype=Name.Image,
        Width=64,
        Height=64,
        BitsPerComponent=1,
        **({'ImageMask': True} if mask == 'Mask' else {'ColorSpace': Name.DeviceGray}),
    )
    result = opt.extract_image_generic(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(2)
    )
    assert result is not None and result.ext == '.jpg'
    with Image.open(opt.jpg_name(tmp_path, 1)) as im:
        assert im.mode == mode


@pytest.mark.parametrize(
    'key, value',
    [
        # A .jpg file cannot express this, so pikepdf would decode the image
        ('/DecodeParms', Dictionary(ColorTransform=0)),
        # The transparent color would change when the JPEG is recompressed
        ('/Mask', Array([254, 255, 0, 1, 0, 1])),
    ],
)
def test_jpeg_that_cannot_be_recompressed_is_left_alone(tmp_path, key, value):
    pdf, image = _pdf_with_jpeg()
    image[key] = value
    result = opt.extract_image_generic(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(2)
    )
    assert result is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('level', [1, 2, 3])
def test_jpeg_is_never_transcoded_to_png(tmp_path, monkeypatch, level):
    """A JPEG must not be re-encoded as a PNG.

    Below --optimize 2 OCRmyPDF declines to re-encode JPEGs, and such an image
    used to fall through to the PNG branch, where it was decoded and saved as a
    PNG. That PNG is only ever consumed at --optimize 2 and above, so the work
    was discarded, and any future use of it would apply lossy PNG quantization
    to a JPEG.
    """
    monkeypatch.setattr(ghostscript, 'jpeg_truncation_bug', lambda: False)
    pdf, image = _pdf_with_jpeg()
    result = opt.extract_image_generic(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(level)
    )
    assert result is None or result.ext == '.jpg'
    assert not list(tmp_path.glob('*.png'))


@pytest.mark.parametrize(('level', 'n_pngs'), [(1, 0), (2, 3), (3, 3)])
def test_pngs_are_extracted_only_if_they_are_used(resources, tmp_path, level, n_pngs):
    """Only pngquant uses the PNGs, and it only runs at --optimize 2 and above."""
    with pikepdf.open(resources / 'multipage.pdf') as pdf:
        del pdf.pages[1]  # its image is slow to decode
        _, pngs = opt.extract_images_generic(pdf, tmp_path, _optimize_options(level))
    assert len(list(tmp_path.glob('*.png'))) == n_pngs
    assert len(pngs) == n_pngs


def test_jpeg_extracted_as_jpeg_when_jpegs_are_optimized(tmp_path):
    pdf, image = _pdf_with_jpeg()
    result = opt.extract_image_generic(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(2)
    )
    assert result is not None and result.ext == '.jpg'


@pytest.mark.parametrize('level', [2, 3])
@pytest.mark.parametrize('damage', ['truncated', 'not a JPEG'])
def test_damaged_jpeg_is_left_unchanged(tmp_path, caplog, level, damage):
    """One JPEG that Pillow cannot decode must not stop the optimization."""
    rng = random.Random(0)
    buf = BytesIO()
    noise = Image.frombytes('RGB', (128, 128), rng.randbytes(128 * 128 * 3))
    noise.save(buf, format='JPEG', quality=95)
    good_jpeg = buf.getvalue()
    if damage == 'truncated':
        bad_jpeg = good_jpeg[: len(good_jpeg) // 2]
    else:
        bad_jpeg = b'\x00' * 200 + good_jpeg

    in_pdf, out_pdf = tmp_path / 'in.pdf', tmp_path / 'out.pdf'
    with pikepdf.new() as pdf:
        for jpeg in (bad_jpeg, good_jpeg):
            page = pdf.add_blank_page()
            image = pikepdf.Stream(pdf, jpeg)
            image.Type = Name.XObject
            image.Subtype = Name.Image
            image.Width = image.Height = 128
            image.BitsPerComponent = 8
            image.ColorSpace = Name.DeviceRGB
            image.Filter = Name.DCTDecode
            page.add_resource(image, Name.XObject, Name.Im0)
            page.Contents = pdf.make_stream(b'q 612 0 0 612 0 0 cm /Im0 Do Q')
        pdf.save(in_pdf)

    opt.main(in_pdf, out_pdf, level)

    assert 'could not be optimized' in caplog.text
    with pikepdf.open(out_pdf) as pdf:
        bad, good = (page.Resources.XObject.Im0 for page in pdf.pages)
        assert good.get_int(Name.Length) < len(good_jpeg)
        bad_out = bad.read_raw_bytes()
        if opt._already_flate_encoded(bad):  # which is lossless
            bad_out = zlib.decompress(bad_out)
        assert bad_out == bad_jpeg


def test_jpeg_write_error_is_not_mistaken_for_damage(tmp_path, monkeypatch):
    """A full disk, for example, must not be reported as a damaged image."""
    in_jpg = tmp_path / 'in.jpg'
    Image.new('RGB', (64, 64), 'red').save(in_jpg)

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, 'No space left on device')

    monkeypatch.setattr(Image.Image, 'save', disk_full)
    with pytest.raises(OSError, match='No space left'):
        opt._optimize_jpeg(1, in_jpg, tmp_path / 'opt.jpg', 75)


def _pdf_with_one_bit_iccbased_image(width=64, height=64):
    """A one-image PDF whose image is 1 bit per component in an ICCBased space.

    Kept comfortably above the minimum dimensions and stream size that
    extract_image_filter() requires, so that a None result is attributable to
    the behaviour under test.
    """
    pdf = pikepdf.new()
    profile = pikepdf.Stream(pdf, b'\x00' * 128)
    profile.N = 1
    # Noise rather than a repeating pattern, so the compressed stream stays
    # above the minimum size extract_image_filter() insists on.
    rng = random.Random(0)
    samples = bytes(rng.getrandbits(8) for _ in range((width // 8) * height))
    image = pikepdf.Stream(pdf, zlib.compress(samples))
    image.Subtype = Name.Image
    image.Width = width
    image.Height = height
    image.BitsPerComponent = 1
    image.ColorSpace = Array([Name.ICCBased, profile])
    image.Filter = Name.FlateDecode
    return pdf, image


def test_one_bit_image_is_left_to_the_jbig2_pass(tmp_path):
    """1 bpc images belong to JBIG2, which encodes them better than PNG."""
    pdf, image = _pdf_with_one_bit_iccbased_image()
    assert PdfImage(image).bits_per_component == 1
    # Guard against the image being rejected for an unrelated reason.
    assert extract_image_filter(image, 1) is not None

    result = opt.extract_image_generic(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(3)
    )
    assert result is None
    assert not list(tmp_path.iterdir()), "nothing should have been extracted"


@pytest.mark.skipif(not jbig2enc.available(), reason='need jbig2enc')
def test_one_bit_iccbased_image_is_extracted_for_jbig2(tmp_path):
    """The JBIG2 pass neutralizes the colorspace, so ICCBased is handled there."""
    pdf, image = _pdf_with_one_bit_iccbased_image()
    result = opt.extract_image_jbig2(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(3)
    )
    assert result is not None
    assert result.ext.startswith('.prejbig2')
    # The image's own colorspace must be restored after extraction.
    assert image.ColorSpace[0] == Name.ICCBased


def _one_bit_colorspace(pdf, name):
    if name == 'ICCBased':
        profile = files('ocrmypdf.data').joinpath('sRGB.icc').read_bytes()
        return Array([Name.ICCBased, pikepdf.Stream(pdf, profile, N=3)])
    if name == 'Lab':
        return Array([Name.Lab, Dictionary(WhitePoint=[0.95, 1, 1.09])])
    if name == 'Indexed':
        return Array([Name.Indexed, Name.DeviceRGB, 1, b'\xff\xff\xff\xff\x00\x00'])
    if name == 'Indexed DeviceN':
        devicen = _one_bit_colorspace(pdf, 'DeviceN')
        return Array([Name.Indexed, devicen, 1, b'\x00\x00\xff\xff'])
    tint = Dictionary(FunctionType=2, Domain=[0, 1], C0=[1, 1, 1], C1=[1, 0, 0], N=1)
    if name == 'Separation':
        return Array([Name.Separation, Name.Red, Name.DeviceRGB, tint])
    if name == 'DeviceN with 1 colorant':
        return Array([Name.DeviceN, [Name.Red], Name.DeviceRGB, tint])
    if name == 'DeviceN':
        tint = pikepdf.Stream(
            pdf, b'{ 0 }', FunctionType=4, Domain=[0, 1, 0, 1], Range=[0, 1] * 3
        )
        return Array([Name.DeviceN, [Name.Red, Name.Blue], Name.DeviceRGB, tint])
    return Name('/' + name)


@pytest.mark.parametrize(
    'colorspace, channels',
    [
        ('DeviceRGB', 3),
        ('DeviceCMYK', 4),
        ('ICCBased', 3),
        ('Lab', 3),
        ('DeviceN', 2),
        ('DeviceGray', 1),
        ('Indexed', 1),
        ('Indexed DeviceN', 1),
        ('Separation', 1),
        ('DeviceN with 1 colorant', 1),
    ],
)
def test_jbig2_needs_one_channel(tmp_path, monkeypatch, colorspace, channels):
    """JBIG2 has one bit per pixel, so it cannot hold one bit per channel."""
    monkeypatch.setattr(jbig2enc, 'available', lambda: True)
    pdf, image = _pdf_with_one_bit_iccbased_image(width=64 * channels)
    image.Width = 64
    image.ColorSpace = _one_bit_colorspace(pdf, colorspace)

    result = opt.extract_image_jbig2(
        pdf=pdf, root=tmp_path, image=image, xref=1, options=_optimize_options(1)
    )
    assert (result is not None) == (channels == 1)


@pytest.mark.parametrize('growth, expected', [(-1, Name.JBIG2Decode), (1, None)])
def test_jbig2_made_larger_is_not_used(tmp_path, growth, expected):
    pdf, image = _pdf_with_one_bit_iccbased_image()
    image = pdf.make_indirect(image)
    original = image.read_raw_bytes()

    def convert_single(_cwd, _infile, outfile, _threshold):
        outfile.write_bytes(b'\x00' * (len(original) + growth))

    options = SimpleNamespace(jobs=1, jbig2_threshold=0.85, progress_bar=False)
    with patch.object(jbig2enc, 'convert_single', side_effect=convert_single):
        opt.convert_to_jbig2(
            pdf,
            [opt.XrefExt(image.objgen[0], '.prejbig2.png')],
            tmp_path,
            options,
            opt.DEFAULT_EXECUTOR,
        )

    if expected is None:
        assert image.Filter == Name.FlateDecode
        assert image.read_raw_bytes() == original
    else:
        assert image.Filter == expected


def test_is_larger_does_not_read_the_original_image(tmp_path):
    pdf, image = _pdf_with_one_bit_iccbased_image()
    pdf.Root.TestImage = pdf.make_indirect(image)
    pdf.save(tmp_path / 'saved.pdf')
    with pikepdf.open(tmp_path / 'saved.pdf') as saved:
        original = saved.Root.TestImage
        size = len(original.read_raw_bytes())
        spy = Mock(wraps=original)

        assert opt._is_larger(b'\x00' * (size + 1), spy)
        assert not opt._is_larger(b'\x00' * size, spy)
        spy.read_raw_bytes.assert_not_called()


def test_extract_image_filter_with_no_compression_filter():
    """An uncompressed image has no filter to inspect, and is not extractable."""
    image = Dictionary()
    image.Subtype = Name.Image
    image.Length = 200
    image.Width = 10
    image.Height = 10
    image.BitsPerComponent = 8
    image.ColorSpace = Name.DeviceGray
    assert extract_image_filter(image, None) is None


def test_uncompressed_image_is_skipped_quietly(tmp_path, caplog):
    """Declining an uncompressed image is routine, not an error worth warning about."""
    width = height = 64
    pdf = pikepdf.new()
    image = pikepdf.Stream(pdf, b'\x80' * width * height)
    image.Subtype = Name.Image
    image.Width = width
    image.Height = height
    image.BitsPerComponent = 8
    image.ColorSpace = Name.DeviceGray
    page = pdf.add_blank_page(page_size=(width, height))
    page.Resources = Dictionary(XObject=Dictionary(Im0=image))

    caplog.set_level(logging.DEBUG, logger='ocrmypdf.optimize')
    results = list(
        opt.extract_images(
            pdf, tmp_path, _optimize_options(1), opt.extract_image_generic
        )
    )

    assert results == []
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def _pdf_with_image(payload: bytes, filter_name, width=64, height=64):
    pdf = pikepdf.new()
    image = pikepdf.Stream(pdf, payload)
    image.Subtype = Name.Image
    image.Width = width
    image.Height = height
    image.BitsPerComponent = 8
    image.ColorSpace = Name.DeviceGray
    if filter_name is not None:
        image.Filter = filter_name
    page = pdf.add_blank_page(page_size=(width, height))
    page.Resources = Dictionary(XObject=Dictionary(Im0=image))
    return pdf


def _saved_filter(pdf, **save_settings):
    buf = BytesIO()
    pdf.save(buf, **save_settings)
    with pikepdf.open(buf) as saved:
        return saved.pages[0].Resources.XObject.Im0.get(Name.Filter)


_SAMPLES = bytes(range(256)) * 16


def _run_length_encode(data: bytes) -> bytes:
    """PDF RunLengthDecode, literal runs only."""
    out = bytearray()
    for i in range(0, len(data), 128):
        chunk = data[i : i + 128]
        out.append(len(chunk) - 1)
        out += chunk
    out.append(128)  # EOD
    return bytes(out)


@pytest.mark.parametrize('output_type', ['pdf', 'pdfa-1'])
def test_saving_compresses_an_uncompressed_image(output_type):
    """The optimizer declines uncompressed images because saving handles them.

    extract_image_filter() returns None for an image with no /Filter. That is
    only the right call because pdf.save(compress_streams=True) Flate-encodes
    such a stream.
    """
    pdf = _pdf_with_image(_SAMPLES, None)
    assert extract_image_filter(pdf.pages[0].Resources.XObject.Im0, 1) is None
    assert _saved_filter(pdf, **get_pdf_save_settings(output_type)) == Name.FlateDecode


@pytest.mark.parametrize('output_type', ['pdf', 'pdfa-1'])
def test_saving_re_encodes_a_general_purpose_filter_as_flate(output_type):
    """Saving modernizes qpdf's "generalized" filters, so the optimizer need not.

    /ASCIIHexDecode stands in for that class, which also includes /LZWDecode.
    """
    payload = _SAMPLES.hex().encode() + b'>'
    pdf = _pdf_with_image(payload, Name.ASCIIHexDecode)
    assert _saved_filter(pdf, **get_pdf_save_settings(output_type)) == Name.FlateDecode


@pytest.mark.parametrize('output_type', ['pdf', 'pdfa-1'])
def test_saving_does_not_modernize_run_length_encoding(output_type):
    """Qpdf treats /RunLengthDecode as an image filter, not a general one.

    Unlike /LZWDecode and /ASCIIHexDecode it survives a save at the decode
    levels OCRmyPDF uses, so it is the one obsolete encoding that saving does
    not take care of. Recorded so a change in qpdf is noticed rather than
    silently widening what saving covers.
    """
    payload = _run_length_encode(_SAMPLES)
    assert (
        _saved_filter(
            _pdf_with_image(payload, Name.RunLengthDecode),
            **get_pdf_save_settings(output_type),
        )
        == Name.RunLengthDecode
    )
    # It would be converted if OCRmyPDF asked for a deeper decode level.
    assert (
        _saved_filter(
            _pdf_with_image(payload, Name.RunLengthDecode),
            compress_streams=True,
            stream_decode_level=pikepdf.StreamDecodeLevel.specialized,
        )
        == Name.FlateDecode
    )
