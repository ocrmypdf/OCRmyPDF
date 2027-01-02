# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 Himavanth Karpurapu
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import logging
import warnings
import zlib
from unittest.mock import Mock

import pikepdf
import pytest
from PIL import Image
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from ocrmypdf import _metadata, _pipeline, pdfinfo
from ocrmypdf._options import OcrOptions
from ocrmypdf._pipeline import _select_raster_device
from ocrmypdf.helpers import Resolution
from ocrmypdf.pdfinfo import Encoding
from ocrmypdf.pluginspec import GhostscriptRasterDevice

warnings.filterwarnings(
    "ignore", category=DeprecationWarning, module="reportlab.lib.rl_safe_eval"
)


@pytest.fixture(scope='session')
def rgb_image():
    im = Image.new('RGB', (8, 8))
    im.putpixel((4, 4), (255, 0, 0))
    im.putpixel((5, 5), (0, 255, 0))
    im.putpixel((6, 6), (0, 0, 255))
    return ImageReader(im)


DUMMY_OVERSAMPLE_RESOLUTION = Resolution(42.0, 42.0)
VECTOR_RESOLUTION = Resolution(_pipeline.VECTOR_PAGE_DPI, _pipeline.VECTOR_PAGE_DPI)


@pytest.mark.parametrize(
    'image, text, vector, result',
    [
        (False, False, False, VECTOR_RESOLUTION),
        (False, True, False, VECTOR_RESOLUTION),
        (True, False, False, DUMMY_OVERSAMPLE_RESOLUTION),
        (True, True, False, VECTOR_RESOLUTION),
        (False, False, True, VECTOR_RESOLUTION),
        (False, True, True, VECTOR_RESOLUTION),
        (True, False, True, VECTOR_RESOLUTION),
        (True, True, True, VECTOR_RESOLUTION),
    ],
)
def test_dpi_needed(image, text, vector, result, rgb_image, outdir):
    c = Canvas(str(outdir / 'dpi.pdf'), pagesize=(5 * inch, 5 * inch))
    if image:
        c.drawImage(rgb_image, 1 * inch, 1 * inch, width=1 * inch, height=1 * inch)
    if text:
        c.drawString(1 * inch, 4 * inch, "Actual text")
    if vector:
        c.ellipse(3 * inch, 3 * inch, 4 * inch, 4 * inch)
    c.showPage()
    c.save()

    pi = pdfinfo.PdfInfo(outdir / 'dpi.pdf')
    pageinfo = pi[0]
    ctx = Mock()
    ctx.options.oversample = DUMMY_OVERSAMPLE_RESOLUTION[0]
    ctx.pageinfo = pageinfo

    assert _pipeline.get_canvas_square_dpi(ctx) == result
    assert _pipeline.get_page_square_dpi(ctx) == result


def test_dpi_invisible_text_layer_uses_image_dpi(outdir):
    # A scan with an invisible text layer from prior OCR must be rasterized
    # at the scan's resolution, not upsampled to the vector page resolution.
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(2 * 72, 2 * 72))
    image = pikepdf.Stream(pdf, bytes([128]) * (300 * 300))
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width, image.Height = 300, 300
    image.ColorSpace = pikepdf.Name.DeviceGray
    image.BitsPerComponent = 8
    font = pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
    )
    page.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Im0=image), Font=pikepdf.Dictionary(F1=font)
    )
    page.Contents = pikepdf.Stream(
        pdf,
        b'q 144 0 0 144 0 0 cm /Im0 Do Q BT 3 Tr /F1 12 Tf 10 10 Td (Hello) Tj ET',
    )
    pdf.save(outdir / 'invisible.pdf')

    ctx = Mock()
    ctx.options.oversample = 0
    ctx.options.is_force_mode = True
    ctx.pageinfo = pdfinfo.PdfInfo(outdir / 'invisible.pdf')[0]
    assert ctx.pageinfo.has_text

    assert _pipeline.get_page_square_dpi(ctx) == Resolution(150, 150)
    assert _pipeline.get_canvas_square_dpi(ctx) == Resolution(150, 150)


def _mixed_dpi_page_context(path, patches):
    """Build a 2x2 inch page from (dpi, x, y, size) image patches, in inches."""
    c = Canvas(str(path), pagesize=(2 * inch, 2 * inch))
    for dpi, x, y, size in patches:
        pixels = round(dpi * size)
        im = ImageReader(Image.new('L', (pixels, pixels), 128))
        c.drawImage(im, x * inch, y * inch, width=size * inch, height=size * inch)
    c.showPage()
    c.save()
    ctx = Mock()
    ctx.options.oversample = 0
    ctx.pageinfo = pdfinfo.PdfInfo(path)[0]
    return ctx


def test_image_dpi_full_page_high_res_layer(outdir, caplog):
    # A low resolution background under a high resolution layer that also
    # covers the whole page (e.g. an MRC scan's text layer) must be rendered
    # at the high resolution.
    ctx = _mixed_dpi_page_context(
        outdir / 'layers.pdf', [(150, 0, 0, 2), (300, 0, 0, 2)]
    )
    assert _pipeline.calculate_image_dpi(ctx) == Resolution(300, 300)
    with caplog.at_level(logging.WARNING):
        raster_dpi = _pipeline.calculate_raster_dpi(ctx)
    assert raster_dpi.canvas == Resolution(300, 300)
    assert 'Weighted average image DPI' not in caplog.text


def test_image_dpi_small_high_res_patch(outdir, caplog):
    # A small high resolution patch should not force the whole page to be
    # rendered at its resolution.
    ctx = _mixed_dpi_page_context(
        outdir / 'patch.pdf', [(150, 0, 0, 2), (600, 0.5, 0.5, 0.2)]
    )
    image_dpi = _pipeline.calculate_image_dpi(ctx)
    assert image_dpi.x < 200
    with caplog.at_level(logging.WARNING):
        _pipeline.calculate_raster_dpi(ctx)
    assert 'Weighted average image DPI' in caplog.text


def test_image_dpi_only_small_high_res_images(outdir, caplog):
    # Issue #1807: when every image on a page is small and very high DPI (with
    # no lower-DPI background image to average against), the uncovered page
    # area should still prevent rasterizing the entire page at that extreme DPI.
    pdf_path = outdir / 'small_high_dpi.pdf'
    c = Canvas(str(pdf_path), pagesize=(8.5 * inch, 11 * inch))
    im = ImageReader(Image.new('L', (5784, 1448), 128))
    c.drawImage(im, 1 * inch, 9 * inch, width=1.1 * inch, height=0.275 * inch)
    c.drawImage(im, 1 * inch, 4 * inch, width=1.1 * inch, height=0.275 * inch)
    c.rect(0.5 * inch, 0.5 * inch, 7.5 * inch, 10 * inch)
    c.drawString(1 * inch, 8 * inch, "Form W-2")
    c.showPage()
    c.save()

    ctx = Mock()
    ctx.options.oversample = 0
    ctx.pageinfo = pdfinfo.PdfInfo(pdf_path)[0]

    image_dpi = _pipeline.calculate_image_dpi(ctx)
    assert image_dpi.x < 450
    with caplog.at_level(logging.WARNING):
        raster_dpi = _pipeline.calculate_raster_dpi(ctx)
    assert raster_dpi.canvas.x < 450
    assert 'Weighted average image DPI' in caplog.text


def test_force_ocr_small_extreme_dpi_images_succeeds(outdir):
    # End-to-end reproduction of #1807 with pypdfium2 rasterization.
    import ocrmypdf

    pdf_path = outdir / 'fw2_like.pdf'
    out_path = outdir / 'out.pdf'
    c = Canvas(str(pdf_path), pagesize=(8.5 * inch, 11 * inch))
    im = ImageReader(Image.new('RGB', (5784, 1448), (200, 200, 200)))
    c.drawImage(im, 1 * inch, 9 * inch, width=1.1 * inch, height=0.275 * inch)
    c.drawImage(im, 1 * inch, 4 * inch, width=1.1 * inch, height=0.275 * inch)
    c.drawString(1 * inch, 8 * inch, "Form W-2")
    c.showPage()
    c.save()

    exit_code = ocrmypdf.ocr(
        pdf_path,
        out_path,
        force_ocr=True,
        ocr_engine='none',
        optimize=0,
        progress_bar=False,
    )
    assert exit_code == ocrmypdf.ExitCode.ok
    assert out_path.exists()


@pytest.mark.parametrize(
    # Name for nicer -v output
    'name,input,output',
    (
        (
            'empty_input',
            # Input:
            (),
            # Output:
            (),
        ),
        (
            'no_values',
            # Input:
            ('', '', '', '', ''),
            # Output:
            (((1, 5), None),),
        ),
        (
            'no_empty_values',
            # Input:
            ('v', 'w', 'x', 'y', 'z'),
            # Output:
            (
                ((1, 1), 'v'),
                ((2, 2), 'w'),
                ((3, 3), 'x'),
                ((4, 4), 'y'),
                ((5, 5), 'z'),
            ),
        ),
        (
            'skip_head',
            # Input:
            ('', '', 'x', 'y', 'z'),
            # Output:
            (
                ((1, 2), None),
                ((3, 3), 'x'),
                ((4, 4), 'y'),
                ((5, 5), 'z'),
            ),
        ),
        (
            'skip_tail',
            # Input:
            ('x', 'y', 'z', '', ''),
            # Output:
            (
                ((1, 1), 'x'),
                ((2, 2), 'y'),
                ((3, 3), 'z'),
                ((4, 5), None),
            ),
        ),
        (
            'range_in_middle',
            # Input:
            ('x', '', '', '', 'y'),
            # Output:
            (
                ((1, 1), 'x'),
                ((2, 4), None),
                ((5, 5), 'y'),
            ),
        ),
        (
            'range_in_middle_2',
            # Input:
            ('x', '', '', 'y', '', '', '', 'z'),
            # Output:
            (
                ((1, 1), 'x'),
                ((2, 3), None),
                ((4, 4), 'y'),
                ((5, 7), None),
                ((8, 8), 'z'),
            ),
        ),
    ),
)
def test_enumerate_compress_ranges(name, input, output):
    assert output == tuple(
        ((r.first, r.last), r.item) for r in _pipeline.enumerate_compress_ranges(input)
    )


@pytest.mark.parametrize(
    'encodings, expected',
    [
        # Empty images list returns False
        ([], False),
        # Single JPEG returns True
        ([Encoding.jpeg], True),
        # Single flate_jpeg returns True
        ([Encoding.flate_jpeg], True),
        # Mix of jpeg and flate_jpeg returns True
        ([Encoding.jpeg, Encoding.flate_jpeg], True),
        # Non-JPEG encoding returns False
        ([Encoding.flate], False),
        # Mix with non-JPEG returns False
        ([Encoding.jpeg, Encoding.flate], False),
        ([Encoding.flate_jpeg, Encoding.flate], False),
    ],
)
def test_should_visible_page_image_use_jpg(encodings, expected):
    """Test that should_visible_page_image_use_jpg correctly handles flate_jpeg."""
    pageinfo = Mock()
    pageinfo.images = [Mock(enc=enc) for enc in encodings]
    assert _pipeline.should_visible_page_image_use_jpg(pageinfo) == expected


def _make_image_mask_pdf(path, content_fill: bytes):
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(72, 72))
    mask = pikepdf.Stream(pdf, bytes([0x7E] * 8))
    mask.Type = pikepdf.Name.XObject
    mask.Subtype = pikepdf.Name.Image
    mask.Width = 8
    mask.Height = 8
    mask.ImageMask = True
    mask.BitsPerComponent = 1
    name = pdf.pages[0].add_resource(mask, pikepdf.Name.XObject)
    pdf.pages[0].Contents = pikepdf.Stream(
        pdf, b"q 72 0 0 72 0 0 cm %s %s Do Q" % (content_fill, bytes(name))
    )
    pdf.save(path)
    return path


def test_select_device_gray_mask(tmp_path):
    p = _make_image_mask_pdf(tmp_path / 'g.pdf', b"0.263 0.263 0.263 rg")
    pageinfo = pdfinfo.PdfInfo(p)[0]
    assert _select_raster_device(pageinfo) == GhostscriptRasterDevice.PNGGRAY


def test_select_device_color_mask(tmp_path):
    p = _make_image_mask_pdf(tmp_path / 'c.pdf', b"0.8 0.2 0.2 rg")
    pageinfo = pdfinfo.PdfInfo(p)[0]
    assert _select_raster_device(pageinfo) == GhostscriptRasterDevice.PNG16M


def test_select_device_black_mask_stays_mono(tmp_path):
    p = _make_image_mask_pdf(tmp_path / 'b.pdf', b"0 g")
    pageinfo = pdfinfo.PdfInfo(p)[0]
    assert _select_raster_device(pageinfo) == GhostscriptRasterDevice.PNGMONOD


@pytest.mark.parametrize(
    'base, palette, device',
    [
        ('/DeviceRGB', '000000 ffffff', GhostscriptRasterDevice.PNGMONOD),
        ('/DeviceRGB', 'ffffff 000000', GhostscriptRasterDevice.PNGMONOD),
        ('/DeviceRGB', 'ffffff d2aa00', GhostscriptRasterDevice.PNG16M),
        ('/DeviceRGB', '000078 000000', GhostscriptRasterDevice.PNG16M),
        ('/DeviceRGB', 'ffffff 808080', GhostscriptRasterDevice.PNGGRAY),
        ('/DeviceGray', '00 ff', GhostscriptRasterDevice.PNGMONOD),
        ('/DeviceGray', '40 c0', GhostscriptRasterDevice.PNGGRAY),
        ('/DeviceCMYK', '00000000 000000ff', GhostscriptRasterDevice.PNGMONOD),
        ('/DeviceCMYK', '00000000 0000ff00', GhostscriptRasterDevice.PNG16M),
        ('/DeviceRGB', 'ffffff', GhostscriptRasterDevice.PNG16M),  # incomplete
    ],
)
def test_select_device_1bit_palette(tmp_path, base, palette, device):
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(72, 72))
    image = pikepdf.Stream(pdf, b'\xf0' * 8)
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = 8
    image.Height = 8
    image.BitsPerComponent = 1
    image.ColorSpace = pikepdf.Array(
        [
            pikepdf.Name.Indexed,
            pikepdf.Name(base),
            1,
            pikepdf.String(bytes.fromhex(palette)),
        ]
    )
    name = pdf.pages[0].add_resource(image, pikepdf.Name.XObject)
    pdf.pages[0].Contents = pikepdf.Stream(
        pdf, b"q 72 0 0 72 0 0 cm %s Do Q" % bytes(name)
    )
    pdf.save(tmp_path / 'palette.pdf')

    pageinfo = pdfinfo.PdfInfo(tmp_path / 'palette.pdf')[0]
    assert _select_raster_device(pageinfo) == device


@pytest.mark.parametrize(
    'colorspace, device',
    [
        ('/DeviceRGB', GhostscriptRasterDevice.PNG16M),
        ('/DeviceCMYK', GhostscriptRasterDevice.PNG16M),
        ('[/Lab << /WhitePoint [0.95 1 1.09] >>]', GhostscriptRasterDevice.PNG16M),
        (
            '[/DeviceN [/Red /Blue] /DeviceRGB << /FunctionType 4 >>]',
            GhostscriptRasterDevice.PNG16M,
        ),
        (
            '[/DeviceN [/Black] /DeviceGray << /FunctionType 4 >>]',
            GhostscriptRasterDevice.PNGMONOD,
        ),
        ('/DeviceGray', GhostscriptRasterDevice.PNGMONOD),
    ],
)
def test_select_device_1bit_channels(tmp_path, colorspace, device):
    """One bit in each of several channels is not black and white."""
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(72, 72))
    image = pikepdf.Stream(pdf, b'\xf0' * 32)
    image.Type = pikepdf.Name.XObject
    image.Subtype = pikepdf.Name.Image
    image.Width = 8
    image.Height = 8
    image.BitsPerComponent = 1
    image.ColorSpace = pikepdf.Object.parse(colorspace.encode())
    name = pdf.pages[0].add_resource(image, pikepdf.Name.XObject)
    pdf.pages[0].Contents = pikepdf.Stream(
        pdf, b"q 72 0 0 72 0 0 cm %s Do Q" % bytes(name)
    )
    pdf.save(tmp_path / 'channels.pdf')

    pageinfo = pdfinfo.PdfInfo(tmp_path / 'channels.pdf')[0]
    assert _select_raster_device(pageinfo) == device


@pytest.mark.parametrize(
    'content, annotation, device',
    [
        (b'BT 0 g (Hi) Tj ET', None, GhostscriptRasterDevice.PNGMONOD),
        (b'BT 0.5 g (Hi) Tj ET', None, GhostscriptRasterDevice.PNGGRAY),
        (b'BT 0.8 0.2 0.2 rg (Hi) Tj ET', None, GhostscriptRasterDevice.PNG16M),
        (b'BT 0.8 0.2 0.2 rg 3 Tr (Hi) Tj ET', None, GhostscriptRasterDevice.PNGMONOD),
        (b'', '/Highlight', GhostscriptRasterDevice.PNG16M),
        (b'', '/Link', GhostscriptRasterDevice.PNGMONOD),
    ],
)
def test_select_device_visible_page(tmp_path, content, annotation, device):
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(72, 72))
    pdf.pages[0].Contents = pikepdf.Stream(pdf, content)
    if annotation:
        annot = pikepdf.Dictionary(Subtype=pikepdf.Name(annotation))
        pdf.pages[0].Annots = pikepdf.Array([annot])
    pdf.save(tmp_path / 'page.pdf')
    pageinfo = pdfinfo.PdfInfo(tmp_path / 'page.pdf')[0]
    assert _select_raster_device(pageinfo, visible=True) == device
    # The page is kept as it is, so its raster is only used for OCR
    assert _select_raster_device(pageinfo) == GhostscriptRasterDevice.PNGMONOD


# should_linearize is duplicated in _pipeline and _metadata; test both copies so
# they cannot drift apart.
@pytest.mark.parametrize('module', [_pipeline, _metadata], ids=['pipeline', 'metadata'])
@pytest.mark.parametrize(
    'filesize, expected',
    [(999_999, False), (1_000_000, False), (1_000_001, True)],
)
def test_should_linearize_threshold(module, filesize, expected, tmp_path):
    working_file = tmp_path / 'working.pdf'
    working_file.write_bytes(b'\0' * filesize)
    context = Mock()
    context.options.fast_web_view = 1.0  # megabytes
    assert module.should_linearize(working_file, context) is expected


def test_should_linearize_disabled_by_infinite_threshold(tmp_path):
    working_file = tmp_path / 'working.pdf'
    working_file.write_bytes(b'\0' * 5_000_000)
    context = Mock()
    context.options.fast_web_view = float('inf')
    assert _pipeline.should_linearize(working_file, context) is False


def test_triage_pdf_warns_image_dpi_ignored(resources, tmp_path, caplog):
    """--image-dpi is meaningless for PDF input, so triage() says so."""
    caplog.set_level(logging.WARNING)
    output_file = tmp_path / 'triaged.pdf'
    options = Mock()
    options.image_dpi = 100

    result = _pipeline.triage(
        'trivial.pdf', resources / 'trivial.pdf', output_file, options
    )

    assert result == output_file
    assert output_file.exists()
    assert '--image-dpi is being ignored' in caplog.text


def test_triage_pdf_silent_without_image_dpi(resources, tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    output_file = tmp_path / 'triaged.pdf'
    options = Mock()
    options.image_dpi = None

    _pipeline.triage('trivial.pdf', resources / 'trivial.pdf', output_file, options)

    assert '--image-dpi' not in caplog.text


def _predictor_image_pdf(path, filter_as_array):
    """A PDF whose image is Flate-compressed with a TIFF predictor."""
    width, height = 64, 64
    data = zlib.compress(bytes(range(256)) * (width * height * 3 // 256))
    filter_ = pikepdf.Name.FlateDecode
    decodeparms = pikepdf.Dictionary(Predictor=2, Colors=3, Columns=width)
    if filter_as_array:
        filter_ = pikepdf.Array([filter_])
        decodeparms = pikepdf.Array([decodeparms])
    pdf = pikepdf.new()
    image = pikepdf.Stream(pdf, data)
    image.stream_dict = pikepdf.Dictionary(
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=width,
        Height=height,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=filter_,
        DecodeParms=decodeparms,
    )
    pdf.add_blank_page(page_size=(width, height))
    pdf.pages[0].Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=image))
    pdf.pages[0].Contents = pdf.make_stream(b'q 64 0 0 64 0 0 cm /Im0 Do Q')
    pdf.save(path, compress_streams=False)
    return data


@pytest.mark.parametrize('filter_as_array', [True, False])
def test_triage_preserves_flate_predictor(tmp_path, filter_as_array):
    """Triage must not let qpdf strip a Flate predictor (#1620)."""
    input_file = tmp_path / 'predictor.pdf'
    output_file = tmp_path / 'triaged.pdf'
    data = _predictor_image_pdf(input_file, filter_as_array=filter_as_array)
    options = Mock()
    options.image_dpi = None

    _pipeline.triage('predictor.pdf', input_file, output_file, options)

    with pikepdf.open(output_file) as pdf:
        image = pdf.pages[0].Resources.XObject.Im0
        assert image.Filter == pikepdf.Name.FlateDecode
        assert image.DecodeParms.Predictor == 2
        assert image.read_raw_bytes() == data


def test_unwrap_single_filter_arrays():
    pdf = pikepdf.new()
    single = pdf.make_stream(b'x', Filter=pikepdf.Array([pikepdf.Name.FlateDecode]))
    single_dp = pdf.make_stream(
        b'x',
        Filter=pikepdf.Array([pikepdf.Name.FlateDecode]),
        DecodeParms=pikepdf.Array([pikepdf.Dictionary(Predictor=12, Columns=4)]),
    )
    null_dp = pdf.make_stream(
        b'x',
        Filter=pikepdf.Array([pikepdf.Name.FlateDecode]),
        DecodeParms=pikepdf.Array([None]),
    )
    chain = pdf.make_stream(
        b'x',
        Filter=pikepdf.Array([pikepdf.Name.FlateDecode, pikepdf.Name.DCTDecode]),
    )

    _pipeline.unwrap_single_filter_arrays(pdf)

    assert single.Filter == pikepdf.Name.FlateDecode
    assert pikepdf.Name.DecodeParms not in single
    assert single_dp.Filter == pikepdf.Name.FlateDecode
    assert single_dp.DecodeParms.Predictor == 12
    assert null_dp.Filter == pikepdf.Name.FlateDecode
    assert pikepdf.Name.DecodeParms not in null_dp
    assert isinstance(chain.Filter, pikepdf.Array)
    assert len(chain.Filter) == 2


def _make_vector_only_pdf(path, draw_vector=True):
    canvas = Canvas(str(path), pagesize=(4 * inch, 4 * inch))
    if draw_vector:
        canvas.line(1 * inch, 1 * inch, 3 * inch, 3 * inch)
    canvas.showPage()
    canvas.save()
    return path


@pytest.mark.parametrize('mode', ['default', 'skip', 'redo'])
def test_vector_only_page_sent_for_ocr(mode, tmp_path, caplog):
    pdf = _make_vector_only_pdf(tmp_path / 'vector.pdf')
    page_context = Mock()
    page_context.pageinfo = pdfinfo.PdfInfo(pdf)[0]
    page_context.options = OcrOptions(
        input_file=pdf, output_file=tmp_path / 'out.pdf', mode=mode
    )
    caplog.set_level(logging.INFO)

    assert _pipeline.is_ocr_required(page_context)
    assert 'text drawn as vector outlines' in caplog.text


def test_blank_page_not_reported_as_vector(tmp_path, caplog):
    pdf = _make_vector_only_pdf(tmp_path / 'blank.pdf', draw_vector=False)
    page_context = Mock()
    page_context.pageinfo = pdfinfo.PdfInfo(pdf)[0]
    page_context.options = OcrOptions(input_file=pdf, output_file=tmp_path / 'o.pdf')
    caplog.set_level(logging.INFO)

    assert _pipeline.is_ocr_required(page_context)
    assert 'vector outlines' not in caplog.text


@pytest.mark.parametrize('mode', ['default', 'skip'])
@pytest.mark.parametrize('preproc', ['deskew', 'clean_final', 'remove_background'])
def test_vector_only_page_image_preprocessing_is_noop(mode, preproc, tmp_path, caplog):
    pdf = _make_vector_only_pdf(tmp_path / 'vector.pdf')
    page_context = Mock()
    page_context.pageinfo = pdfinfo.PdfInfo(pdf)[0]
    page_context.options = OcrOptions(
        input_file=pdf, output_file=tmp_path / 'out.pdf', mode=mode, **{preproc: True}
    )
    caplog.set_level(logging.INFO)

    assert _pipeline.is_ocr_required(page_context)
    assert 'text drawn as vector outlines' in caplog.text
    assert _pipeline.is_vector_only_page(page_context)


def test_vector_only_page_force_mode_not_noop(tmp_path):
    pdf = _make_vector_only_pdf(tmp_path / 'vector.pdf')
    page_context = Mock()
    page_context.pageinfo = pdfinfo.PdfInfo(pdf)[0]
    page_context.options = OcrOptions(
        input_file=pdf, output_file=tmp_path / 'out.pdf', mode='force', deskew=True
    )
    assert not _pipeline.is_vector_only_page(page_context)


def test_blank_page_with_deskew_still_skipped(tmp_path, caplog):
    pdf = _make_vector_only_pdf(tmp_path / 'blank.pdf', draw_vector=False)
    page_context = Mock()
    page_context.pageinfo = pdfinfo.PdfInfo(pdf)[0]
    page_context.options = OcrOptions(
        input_file=pdf, output_file=tmp_path / 'o.pdf', deskew=True
    )
    caplog.set_level(logging.INFO)

    assert not _pipeline.is_ocr_required(page_context)
    assert not _pipeline.is_vector_only_page(page_context)
    assert 'vector content' not in caplog.text
