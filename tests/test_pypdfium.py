# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-FileCopyrightText: 2026 adityajai119
# SPDX-FileCopyrightText: 2026 fernandogzp
# SPDX-License-Identifier: MPL-2.0

"""Tests for the pypdfium2 rasterizer plugin."""

from __future__ import annotations

import logging
import shutil
from contextlib import closing

import pikepdf
import pytest
from packaging.version import Version
from pikepdf import Array, Dictionary, Name
from PIL import Image, ImageChops, ImageStat

from ocrmypdf.builtin_plugins import pypdfium
from ocrmypdf.builtin_plugins.pypdfium import (
    _bitmap_to_pil,
    _fit_to_size,
    _white,
    check_options,
    rasterize_pdf_page,
)
from ocrmypdf.cli import get_options_and_plugins
from ocrmypdf.exceptions import MissingDependencyError
from ocrmypdf.helpers import Resolution

from .conftest import check_ocrmypdf
from .plugins import tesseract_noop


def _process_image_for_output(*args, **kwargs):
    output = pypdfium._process_image_for_output(*args, **kwargs)
    return output.image, output.format_name


# Ghostscript's raster devices, and the PIL image mode each one must produce.
# Keys are the input image mode; values are the mode after conversion.
UNCHANGED = {mode: mode for mode in ('RGBA', 'RGB', 'L', 'P', '1')}
EXPECTED_MODE: dict[str, dict[str, str]] = {
    'pngmono': dict.fromkeys(UNCHANGED, '1'),
    'pngmonod': dict.fromkeys(UNCHANGED, '1'),
    # grayscale devices leave 1-bit input alone (it is already achromatic)
    'pnggray': {'RGBA': 'L', 'RGB': 'L', 'L': 'L', 'P': 'L', '1': '1'},
    'jpeggray': {'RGBA': 'L', 'RGB': 'L', 'L': 'L', 'P': 'L', '1': '1'},
    'png256': dict.fromkeys(UNCHANGED, 'P'),
    'png16m': dict.fromkeys(UNCHANGED, 'RGB'),
    'jpeg': dict.fromkeys(UNCHANGED, 'RGB'),
    # these devices do no conversion at all
    'pngalpha': UNCHANGED,
    'tiff': UNCHANGED,
    'bogus': UNCHANGED,
}

EXPECTED_FORMAT = {
    'pngmono': 'PNG',
    'pngmonod': 'PNG',
    'pnggray': 'PNG',
    'png256': 'PNG',
    'png16m': 'PNG',
    'pngalpha': 'PNG',
    'jpeg': 'JPEG',
    'jpeggray': 'JPEG',
    'tiff': 'TIFF',
    'bogus': 'PNG',  # unknown devices fall back to PNG
}


def make_image(mode: str) -> Image.Image:
    """Make a small image with some structure, so conversions are meaningful."""
    im = Image.new('RGB', (8, 8), (255, 255, 255))
    for x in range(4):
        for y in range(4):
            im.putpixel((x, y), (10, 90, 200))
    return im.convert(mode)


@pytest.mark.parametrize('raster_device', sorted(EXPECTED_MODE))
@pytest.mark.parametrize('mode', ['RGBA', 'RGB', 'L', 'P', '1'])
def test_process_image_mode_and_format(caplog, mode, raster_device):
    caplog.set_level(logging.WARNING)
    im = make_image(mode)
    out, format_name = _process_image_for_output(
        im,
        raster_device,
        Resolution(200.0, 200.0),
        None,
        stop_on_soft_error=False,
    )
    assert out.mode == EXPECTED_MODE[raster_device][mode]
    assert format_name == EXPECTED_FORMAT[raster_device]
    # Whatever the conversion, the image must survive a save in its own format
    assert out.size == (8, 8)


@pytest.mark.parametrize('raster_device', ['PNGMONO', 'PngGray', 'JPEG', 'TIF'])
def test_process_image_device_name_is_case_insensitive(raster_device):
    out, format_name = _process_image_for_output(
        make_image('RGB'),
        raster_device,
        Resolution(200.0, 200.0),
        None,
        stop_on_soft_error=True,
    )
    expected = {'PNGMONO': ('1', 'PNG'), 'PngGray': ('L', 'PNG')}.get(
        raster_device, ('RGB', {'JPEG': 'JPEG', 'TIF': 'TIFF'}.get(raster_device))
    )
    assert (out.mode, format_name) == expected


def test_process_image_rgba_flattened_onto_white_for_rgb_devices():
    """Transparency must become white, not black, for OCR-friendly output."""
    im = Image.new('RGBA', (4, 4), (0, 0, 0, 0))
    out, _format = _process_image_for_output(
        im,
        'png16m',
        Resolution(200.0, 200.0),
        None,
        stop_on_soft_error=True,
    )
    assert out.mode == 'RGB'
    assert out.getpixel((0, 0)) == (255, 255, 255)


def test_process_image_pngalpha_preserves_transparency():
    im = Image.new('RGBA', (4, 4), (0, 0, 0, 0))
    out, format_name = _process_image_for_output(
        im,
        'pngalpha',
        Resolution(200.0, 200.0),
        None,
        stop_on_soft_error=True,
    )
    assert format_name == 'PNG'
    assert out.getpixel((0, 0)) == (0, 0, 0, 0)


def test_process_image_uses_page_dpi_when_given():
    out, _format = _process_image_for_output(
        make_image('RGB'),
        'png16m',
        Resolution(200.0, 300.0),
        Resolution(42.0, 4242.0),
        stop_on_soft_error=True,
    )
    assert out.info['dpi'] == (42.0, 4242.0)


def test_process_image_falls_back_to_raster_dpi():
    out, _format = _process_image_for_output(
        make_image('RGB'),
        'png16m',
        Resolution(200.0, 300.0),
        None,
        stop_on_soft_error=True,
    )
    assert out.info['dpi'] == (200.0, 300.0)


@pytest.mark.parametrize(
    ('expected_size', 'resized'),
    [
        ((8, 8), False),  # exact match: no resize
        ((13, 13), False),  # off by more than 2 px: leave it alone
        ((9, 9), True),  # off by 1 px: nudge to the expected size
        ((8, 6), True),  # one axis off by 2 px
        ((9, 30), False),  # one axis close, the other far off: not rounding
    ],
)
def test_process_image_corrects_small_dimension_errors(expected_size, resized):
    out, _format = _process_image_for_output(
        make_image('RGB'),
        'png16m',
        Resolution(200.0, 200.0),
        None,
        stop_on_soft_error=True,
        expected_width=expected_size[0],
        expected_height=expected_size[1],
    )
    assert out.size == (expected_size if resized else (8, 8))


def test_unsupported_device_raises_when_stopping_on_soft_error():
    with pytest.raises(ValueError, match='bogus'):
        _process_image_for_output(
            make_image('RGB'),
            'bogus',
            Resolution(200.0, 200.0),
            None,
            stop_on_soft_error=True,
        )


def test_unsupported_device_warns_and_uses_png(caplog):
    caplog.set_level(logging.WARNING)
    out, format_name = _process_image_for_output(
        make_image('RGB'),
        'bogus',
        Resolution(200.0, 200.0),
        None,
        stop_on_soft_error=False,
    )
    assert format_name == 'PNG'
    assert out.mode == 'RGB'
    assert 'Unsupported raster device bogus' in caplog.text


def _options(*args):
    options, _pm = get_options_and_plugins([*args, 'a.pdf', 'b.pdf'])
    return options


def test_check_options_requires_pypdfium2_when_requested(monkeypatch):
    monkeypatch.setattr(pypdfium, 'pdfium', None)
    with pytest.raises(MissingDependencyError, match='pypdfium2'):
        check_options(_options('--rasterizer', 'pypdfium'))


@pytest.mark.parametrize('rasterizer', ['auto', 'ghostscript'])
def test_check_options_tolerates_missing_pypdfium2(monkeypatch, rasterizer):
    """Without an explicit request, a missing pypdfium2 is not an error."""
    monkeypatch.setattr(pypdfium, 'pdfium', None)
    assert check_options(_options('--rasterizer', rasterizer)) is None


def test_check_options_accepts_installed_pypdfium2():
    assert check_options(_options('--rasterizer', 'pypdfium')) is None


def _rasterize(options, input_file, output_file, **kwargs):
    kwargs.setdefault('raster_device', 'png16m')
    kwargs.setdefault('raster_dpi', Resolution(72.0, 72.0))
    kwargs.setdefault('rotation', None)
    kwargs.setdefault('use_cropbox', False)
    kwargs.setdefault('filter_vector', False)
    return rasterize_pdf_page(
        input_file=input_file,
        output_file=output_file,
        pageno=1,
        page_dpi=None,
        stop_on_soft_error=True,
        options=options,
        **kwargs,
    )


def test_rasterize_defers_to_ghostscript_when_selected(resources, outdir):
    """The hook opts out (returns None) so the Ghostscript hook can run."""
    out = outdir / 'out.png'
    assert (
        _rasterize(
            _options('--rasterizer', 'ghostscript'), resources / 'trivial.pdf', out
        )
        is None
    )
    assert not out.exists()


def test_rasterize_defers_when_pypdfium2_unavailable(monkeypatch, resources, outdir):
    monkeypatch.setattr(pypdfium, 'pdfium', None)
    out = outdir / 'out.png'
    assert (
        _rasterize(_options('--rasterizer', 'auto'), resources / 'trivial.pdf', out)
        is None
    )
    assert not out.exists()


def test_rasterize_produces_image_when_selected(resources, outdir):
    src = resources / 'trivial.pdf'
    out = outdir / 'out.png'
    assert _rasterize(_options('--rasterizer', 'pypdfium'), src, out) == out

    with pikepdf.open(src) as pdf:
        mediabox = [float(v) for v in pdf.pages[0].MediaBox]
    # Rendered at 72 dpi, so one pixel per PDF point
    expected_size = (
        round(mediabox[2] - mediabox[0]),
        round(mediabox[3] - mediabox[1]),
    )
    with Image.open(out) as im:
        assert im.mode == 'RGB'
        assert im.size == expected_size
        # PNG stores resolution in pixels/meter, so expect rounding
        assert im.info['dpi'] == pytest.approx((72.0, 72.0), rel=1e-3)


@pytest.mark.parametrize(
    ('rotation', 'swapped'),
    [(90, True), (270, True), (180, False), (0, False)],
)
def test_rasterize_rotation(resources, outdir, rotation, swapped):
    src = resources / 'francais.pdf'
    upright = outdir / 'upright.png'
    rotated = outdir / 'rotated.png'
    options = _options('--rasterizer', 'pypdfium')
    _rasterize(options, src, upright)
    _rasterize(options, src, rotated, rotation=rotation)

    with Image.open(upright) as im1, Image.open(rotated) as im2:
        expected = (im1.size[1], im1.size[0]) if swapped else im1.size
        assert im2.size == expected


def test_rasterize_rotation_adds_to_page_rotate(resources, outdir):
    upright = outdir / 'upright.png'
    rotated_src = outdir / 'rotated.pdf'
    corrected = outdir / 'corrected.png'
    with pikepdf.open(resources / 'francais.pdf') as pdf:
        pdf.pages[0].Rotate = 90
        pdf.save(rotated_src)
    options = _options('--rasterizer', 'pypdfium')
    _rasterize(options, resources / 'francais.pdf', upright)
    _rasterize(options, rotated_src, corrected, rotation=90)

    with Image.open(upright) as im1, Image.open(corrected) as im2:
        assert im2.size == im1.size
        diff = ImageChops.difference(im1.convert('L'), im2.convert('L'))
        assert ImageStat.Stat(diff).mean[0] < 1


def test_rasterize_uses_mediabox_by_default(resources, outdir):
    """CropBox-cropped content must not be lost, to match Ghostscript (#1685)."""
    src = outdir / 'cropped.pdf'
    with pikepdf.open(resources / 'francais.pdf') as pdf:
        mediabox = [float(v) for v in pdf.pages[0].MediaBox]
        pdf.pages[0].CropBox = [
            mediabox[0],
            mediabox[1],
            mediabox[0] + (mediabox[2] - mediabox[0]) / 2,
            mediabox[1] + (mediabox[3] - mediabox[1]) / 2,
        ]
        pdf.save(src)

    options = _options('--rasterizer', 'pypdfium')
    full = outdir / 'full.png'
    cropped = outdir / 'cropped.png'
    _rasterize(options, src, full)
    _rasterize(options, src, cropped, use_cropbox=True)

    with Image.open(full) as im1, Image.open(cropped) as im2:
        assert im1.size == (round(mediabox[2]), round(mediabox[3]))
        assert im2.size[0] < im1.size[0] and im2.size[1] < im1.size[1]


def _page_with_corner_marks(path, cropbox):
    """Write a 300 x 200 pt page with a filled square in each corner."""
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page(page_size=(300, 200))
        page = pdf.pages[0]
        page.obj.Contents = pdf.make_stream(
            b'0 0 20 20 re 280 0 20 20 re 0 180 20 20 re 280 180 20 20 re f'
        )
        page.cropbox = pikepdf.Array(cropbox)
        pdf.save(path)
    return path


@pytest.mark.parametrize(
    'cropbox',
    [
        (0, 0, 300, 70),  # bottom strip: crops height only
        (0, 130, 300, 200),  # top strip
        (0, 0, 100, 200),  # left strip: crops width only
        (200, 0, 300, 200),  # right strip
        (10, 10, 290, 190),  # both axes
    ],
)
@pytest.mark.parametrize('rotation', [None, 90])
def test_rasterize_cropbox_keeps_whole_mediabox(outdir, cropbox, rotation):
    """Content outside the CropBox, in any direction, must be rasterized."""
    src = _page_with_corner_marks(outdir / 'cropped.pdf', cropbox)
    out = outdir / 'out.png'
    _rasterize(_options('--rasterizer', 'pypdfium'), src, out, rotation=rotation)
    with Image.open(out) as im:
        image = im.convert('L')
    if rotation:
        image = image.rotate(-rotation, expand=True)
    assert image.size == (300, 200)
    for x, y in [(10, 10), (290, 10), (10, 190), (290, 190)]:
        assert image.getpixel((x, y)) < 128, (x, y)


@pytest.mark.parametrize('grayscale', [True, False])
def test_bitmap_to_pil_owns_its_pixels(resources, grayscale):
    """The image must survive the bitmap being closed.

    PDFium frees the bitmap's buffer on close, and PIL aliases that buffer for
    some formats, so a view would become a dangling read.
    """
    pdfium = pytest.importorskip('pypdfium2')
    with closing(pdfium.PdfDocument(resources / 'francais.pdf')) as pdf:
        page = pdf[0]
        bitmap = page.render(scale=2, grayscale=grayscale)
        with closing(bitmap):
            image = _bitmap_to_pil(bitmap, None, None)
            assert (bitmap.width, bitmap.height) == image.size
            expected = image.tobytes()
            # Scribbling on the buffer proves the image is a copy, not a view.
            bitmap.buffer[0] ^= 0xFF
        assert image.tobytes() == expected


@pytest.mark.parametrize(
    ('expected', 'result'),
    [
        ((None, None), None),  # no expectation: keep the rendered size
        ((-1, -2), (-1, -2)),  # off by 1 and 2 px: trim to the expected size
        ((-3, -3), None),  # off by more than 2 px: not a rounding error
        ((+1, +1), None),  # rendered short: padded later, once the mode is known
    ],
)
def test_bitmap_to_pil_trims_rounding_overshoot(resources, expected, result):
    pdfium = pytest.importorskip('pypdfium2')
    with closing(pdfium.PdfDocument(resources / 'francais.pdf')) as pdf:
        page = pdf[0]
        bitmap = page.render(scale=2)
        with closing(bitmap):
            rendered = (bitmap.width, bitmap.height)
            offsets = expected
            want = (
                (None, None)
                if offsets == (None, None)
                else (rendered[0] + offsets[0], rendered[1] + offsets[1])
            )
            image = _bitmap_to_pil(bitmap, *want)
            assert image.size == (rendered if result is None else want)


@pytest.mark.parametrize(
    ('mode', 'expected'),
    [
        ('1', 1),
        ('L', 255),
        ('P', 255),
        ('RGB', (255, 255, 255)),
        ('RGBA', (255, 255, 255, 255)),
        ('LA', (255, 255)),  # falls through to ImageColor
        ('CMYK', (255, 255, 255)),  # ditto
    ],
)
def test_white_for_every_mode_we_pad_with(mode, expected):
    assert _white(mode) == expected


@pytest.mark.parametrize(
    ('target', 'description'),
    [((4, 4), 'crop both axes'), ((12, 12), 'pad both axes'), ((4, 12), 'one of each')],
)
def test_fit_to_size_crops_and_pads_without_resampling(target, description):
    image = Image.new('L', (8, 8), 0)
    out = _fit_to_size(image, *target)
    assert out.size == target, description
    # Surviving pixels keep their value; anything added is white.
    assert out.getpixel((0, 0)) == 0
    if target[1] > 8:
        assert out.getpixel((0, 11)) == 255, "padding must be white, not black"


def test_fit_to_size_keeps_the_palette():
    image = Image.new('P', (8, 8), 3)
    image.putpalette([0, 0, 0] * 3 + [10, 20, 30] + [0, 0, 0] * 252)
    out = _fit_to_size(image, 6, 6)
    assert out.mode == 'P'
    assert out.convert('RGB').getpixel((0, 0)) == (10, 20, 30)


def test_bitmap_to_pil_falls_back_for_an_unknown_format():
    """A PDFium format we do not map is handed to pypdfium2, and still copied."""
    source = Image.new('RGB', (4, 4), 'red')

    class UnknownBitmap:
        mode = 'no-such-format'
        width = height = 4

        def to_pil(self):
            return source

    out = _bitmap_to_pil(UnknownBitmap(), None, None)
    assert out.size == (4, 4)
    assert out is not source, "must copy: pypdfium2 may return a view on the buffer"


def _scan_bitmap(size: tuple[int, int]) -> Image.Image:
    """Draw a 1-bit page of small text and one-pixel rules, like a fax scan."""
    from importlib.resources import as_file, files

    from PIL import ImageDraw, ImageFont

    width, height = size
    im = Image.new('1', size, 1)
    draw = ImageDraw.Draw(im)
    with as_file(files('ocrmypdf.data') / 'NotoSans-Regular.ttf') as font_path:
        font = ImageFont.truetype(str(font_path), 12)
        for row, y in enumerate(range(30, height - 30, 22)):
            draw.text((30, y), f"Sample {row:02d}  <1  0.012  1.234", fill=0, font=font)
    for x in range(20, width - 20, 97):
        draw.line([(x, 20), (x, height - 20)], fill=0, width=1)
    for y in range(20, height - 20, 140):
        draw.line([(20, y), (width - 20, y)], fill=0, width=1)
    draw.line([(20, height - 20), (width - 20, 20)], fill=0, width=1)
    return im


def _scan_pdf(path, bitmap: Image.Image, page_size: tuple[float, float]):
    """Write a page that shows ``bitmap`` as a 1-bit image filling the page."""
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page(page_size=page_size)
        image = pikepdf.Stream(pdf, bitmap.tobytes())
        image.Type = pikepdf.Name.XObject
        image.Subtype = pikepdf.Name.Image
        image.Width, image.Height = bitmap.size
        image.ColorSpace = pikepdf.Name.DeviceGray
        image.BitsPerComponent = 1
        name = pdf.pages[0].add_resource(image, pikepdf.Name.XObject)
        pdf.pages[0].Contents = pdf.make_stream(
            b'q %g 0 0 %g 0 0 cm %s Do Q' % (*page_size, bytes(name))
        )
        pdf.save(path)
    return path


def _differing_pixels(a: Image.Image, b: Image.Image) -> int:
    assert a.size == b.size
    diff = ImageChops.difference(a.convert('L'), b.convert('L'))
    return diff.size[0] * diff.size[1] - diff.histogram()[0]


# A full-page 1-bit scan whose resolution is slightly different in x and y, as
# when the page size is rounded to whole points: 149.963 x 150.019 dpi. The
# pipeline asks for the larger of the two in both directions.
SCAN_SIZE = (1685, 1296)
SCAN_PAGE = (809.0, 622.0)
SCAN_DPI = Resolution(
    SCAN_SIZE[0] / SCAN_PAGE[0] * 72.0, SCAN_SIZE[1] / SCAN_PAGE[1] * 72.0
)
SQUARE_SCAN_DPI = Resolution(max(SCAN_DPI.x, SCAN_DPI.y), max(SCAN_DPI.x, SCAN_DPI.y))


@pytest.mark.parametrize('raster_device', ['pngmono', 'pngmonod'])
def test_rasterize_mono_scan_keeps_its_own_pixels(outdir, raster_device):
    """A 1-bit page scan renders pixel for pixel, not resampled and dithered."""
    bitmap = _scan_bitmap(SCAN_SIZE)
    src = _scan_pdf(outdir / 'scan.pdf', bitmap, SCAN_PAGE)
    out = outdir / 'out.png'
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device=raster_device,
        raster_dpi=SQUARE_SCAN_DPI,
    )
    with Image.open(out) as im:
        assert im.mode == '1'
        assert im.size == SCAN_SIZE
        assert _differing_pixels(im, bitmap) == 0
        # The resolution recorded is the scan's own, so text found in the image
        # maps back onto the page exactly.
        assert im.info['dpi'] == pytest.approx((SCAN_DPI.x, SCAN_DPI.y), abs=0.01)


@pytest.mark.parametrize('rotation', [90, 180, 270])
def test_rasterize_mono_scan_keeps_its_own_pixels_when_rotated(outdir, rotation):
    bitmap = _scan_bitmap(SCAN_SIZE)
    src = _scan_pdf(outdir / 'scan.pdf', bitmap, SCAN_PAGE)
    out = outdir / 'out.png'
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device='pngmonod',
        raster_dpi=SQUARE_SCAN_DPI,
        rotation=rotation,
    )
    with Image.open(out) as im:
        assert _differing_pixels(im, bitmap.rotate(rotation, expand=True)) == 0


def test_rasterize_mono_scan_keeps_its_own_pixels_on_rotated_page(outdir):
    """A page that is turned by /Rotate shows the scan turned, pixel for pixel."""
    bitmap = _scan_bitmap(SCAN_SIZE)
    src = _scan_pdf(outdir / 'scan.pdf', bitmap, SCAN_PAGE)
    with pikepdf.open(src, allow_overwriting_input=True) as pdf:
        pdf.pages[0].Rotate = 90
        pdf.save(src)
    out = outdir / 'out.png'
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device='pngmonod',
        raster_dpi=SQUARE_SCAN_DPI,
    )
    with Image.open(out) as im:
        # /Rotate turns the page clockwise; PIL turns counterclockwise.
        assert _differing_pixels(im, bitmap.rotate(-90, expand=True)) == 0


def test_rasterize_mono_oversampled_scan_is_not_dithered(outdir):
    """When the raster must be larger than the scan, its pixels grow, unblurred.

    Smoothing the enlarged image and then dithering it back to 1-bit would break
    one-pixel strokes into dots.
    """
    bitmap = _scan_bitmap((600, 400))
    src = _scan_pdf(outdir / 'scan.pdf', bitmap, (288.0, 192.0))  # 150 dpi
    out = outdir / 'out.png'
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device='pngmonod',
        raster_dpi=Resolution(300.0, 300.0),
    )
    enlarged = bitmap.resize((1200, 800), Image.Resampling.NEAREST)
    with Image.open(out) as im:
        assert im.size == enlarged.size
        assert _differing_pixels(im, enlarged) == 0


def test_rasterize_mono_partial_page_image_keeps_requested_size(outdir):
    """An image that does not fill the page is drawn at the requested size."""
    bitmap = _scan_bitmap(SCAN_SIZE)
    src = _scan_pdf(outdir / 'scan.pdf', bitmap, SCAN_PAGE)
    with pikepdf.open(src, allow_overwriting_input=True) as pdf:
        pdf.pages[0].MediaBox = [0, 0, 900, 700]
        pdf.save(src)
    out = outdir / 'out.png'
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device='pngmonod',
        raster_dpi=SQUARE_SCAN_DPI,
    )
    with Image.open(out) as im:
        assert im.size == (
            round(900 * SQUARE_SCAN_DPI.x / 72),
            round(700 * SQUARE_SCAN_DPI.y / 72),
        )
        colors = im.convert('L').getcolors()
        assert colors is not None
        assert {color for _count, color in colors} <= {0, 255}


def test_rasterize_gray_device_keeps_requested_size(outdir):
    """Only the 1-bit devices take the scan's own pixel grid."""
    src = _scan_pdf(outdir / 'scan.pdf', _scan_bitmap(SCAN_SIZE), SCAN_PAGE)
    out = outdir / 'out.png'
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device='pnggray',
        raster_dpi=SQUARE_SCAN_DPI,
    )
    with Image.open(out) as im:
        assert im.mode == 'L'
        assert im.size == (
            round(SCAN_PAGE[0] * SQUARE_SCAN_DPI.x / 72),
            round(SCAN_PAGE[1] * SQUARE_SCAN_DPI.y / 72),
        )


def test_rasterize_gray_device_still_smooths(resources, outdir):
    """Gray rendering is unchanged: it matches PDFium's own smoothed render."""
    src = resources / 'francais.pdf'
    out = outdir / 'out.png'
    pdfium = pytest.importorskip('pypdfium2')
    dpi = Resolution(100.0, 100.0)
    _rasterize(
        _options('--rasterizer', 'pypdfium'),
        src,
        out,
        raster_device='pnggray',
        raster_dpi=dpi,
    )
    with closing(pdfium.PdfDocument(src)) as pdf, closing(pdf[0]) as page:
        bitmap = page.render(scale=dpi.x / 72, grayscale=True)
        expected = bitmap.to_pil().copy()
    with Image.open(out) as im:
        expected = expected.crop((0, 0, *im.size))
        assert _differing_pixels(im, expected) == 0


@pytest.mark.parametrize('raster_device', ['pngmono', 'pngmonod'])
def test_process_image_mono_thresholds_without_dithering(raster_device):
    """1-bit pages have no real gray, so gray from rendering is thresholded."""
    im = Image.new('L', (16, 16), 100)
    im.paste(200, (8, 0, 16, 16))
    out, _format_name = _process_image_for_output(
        im, raster_device, Resolution(72, 72), None, True
    )
    assert out.mode == '1'
    assert out.crop((0, 0, 8, 16)).getextrema() == (0, 0)
    assert out.crop((8, 0, 16, 16)).getextrema() == (255, 255)


def _vector_filter_pdf(path, rotation):
    """Draw removable vectors and retained content in separate test regions."""
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(120, 100))
        page.obj.Rotate = rotation

        def form(content, resources=None):
            return pdf.make_stream(
                content,
                Type=Name.XObject,
                Subtype=Name.Form,
                BBox=Array([0, 0, 10, 10]),
                Resources=Dictionary() if resources is None else resources,
            )

        square = b'0 0 10 10 re f'
        nested = form(square)
        # The innermost path is beyond PdfPage.get_objects()'s default depth.
        for _ in range(16):
            nested = form(b'/Inner Do', Dictionary(XObject=Dictionary(Inner=nested)))

        type3 = pdf.make_indirect(
            Dictionary(
                Type=Name.Font,
                Subtype=Name.Type3,
                FontBBox=Array([0, 0, 10, 10]),
                FontMatrix=Array([0.1, 0, 0, 0.1, 0, 0]),
                CharProcs=Dictionary(A=pdf.make_stream(b'10 0 d0 ' + square)),
                Encoding=Dictionary(Differences=Array([65, Name.A])),
                FirstChar=65,
                LastChar=65,
                Widths=Array([10]),
                Resources=Dictionary(),
            )
        )
        image = pdf.make_stream(
            b'\x00',
            Type=Name.XObject,
            Subtype=Name.Image,
            Width=1,
            Height=1,
            ColorSpace=Name.DeviceGray,
            BitsPerComponent=1,
        )
        shading = Dictionary(
            ShadingType=2,
            ColorSpace=Name.DeviceGray,
            Coords=Array([35, 74, 45, 74]),
            Function=Dictionary(
                FunctionType=2, Domain=Array([0, 1]), C0=Array([0]), C1=Array([0]), N=1
            ),
        )
        pattern = pdf.make_stream(
            b'0 g ' + square,
            Type=Name.Pattern,
            PatternType=1,
            PaintType=1,
            TilingType=1,
            BBox=Array([0, 0, 10, 10]),
            XStep=10,
            YStep=10,
            Resources=Dictionary(),
        )
        page.obj.Resources = Dictionary(
            XObject=Dictionary(Im=image, Shared=nested),
            Font=Dictionary(
                Ordinary=Dictionary(
                    Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica
                ),
                Type3=type3,
            ),
            Shading=Dictionary(Shade=shading),
            Pattern=Dictionary(Tile=pattern),
        )
        page.obj.Contents = pdf.make_stream(
            b'5 74 10 10 re f 4 w 20 79 m 30 79 l S '
            b'q 35 74 10 10 re W n /Shade sh Q '
            b'q /Pattern cs /Tile scn 50 74 10 10 re f Q '
            b'q 1 0 0 1 65 74 cm /Shared Do Q '
            b'q 1 0 0 1 80 74 cm /Shared Do Q '
            b'q 5 40 10 10 re W n 20 0 0 10 5 40 cm /Im Do Q '
            b'BT /Ordinary 12 Tf 28 40 Td (H) Tj ET '
            b'BT /Type3 10 Tf 45 40 Td (A) Tj ET'
        )
        annot = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Square,
                Rect=Array([95, 74, 105, 84]),
                AP=Dictionary(N=form(square)),
            )
        )
        widget = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot,
                Subtype=Name.Widget,
                Rect=Array([65, 40, 75, 50]),
                FT=Name.Btn,
                T=pikepdf.String('check'),
                V=Name.Yes,
                AS=Name.Yes,
                AP=Dictionary(N=Dictionary(Yes=form(square), Off=form(b''))),
            )
        )
        page.obj.Annots = Array([annot, widget])
        pdf.Root.AcroForm = Dictionary(Fields=Array([widget]))
        pdf.save(path)
    return path


@pytest.mark.parametrize(
    'device,mode', [('pngmono', '1'), ('pnggray', 'L'), ('png16m', 'RGB')]
)
@pytest.mark.parametrize('rotation', [0, 90])
@pytest.mark.parametrize(
    'rasterizer,gs_available',
    [('pypdfium', False), ('auto', False), ('auto', True)],
)
def test_remove_vectors(
    monkeypatch, caplog, outdir, device, mode, rotation, rasterizer, gs_available
):
    monkeypatch.setattr('ocrmypdf._exec.ghostscript.available', lambda: gs_available)
    src = _vector_filter_pdf(outdir / 'objects.pdf', rotation)
    out = outdir / 'out.png'
    options = _options('--rasterizer', rasterizer, '--remove-vectors')

    def render(filter_vector):
        assert (
            _rasterize(
                options, src, out, raster_device=device, filter_vector=filter_vector
            )
            == out
        )
        with Image.open(out) as image:
            assert image.mode == mode
            if rotation:
                return image.transpose(Image.Transpose.ROTATE_90)
            return image.copy()

    check_options(options)
    unfiltered = render(False)
    filtered = render(True).convert('L')
    before = unfiltered.convert('L')

    # Filled path, stroke, shading, pattern, and both invocations of the deep form.
    for x in (10, 25, 40, 55, 70, 85):
        assert before.getpixel((x, 21)) < 128
        assert filtered.getpixel((x, 21)) == 255

    # The annotation, clipped image, ordinary text, Type 3 text and widget
    # all retain their ink. The image's other half remains clipped.
    for box in (
        (95, 16, 105, 26),
        (5, 50, 15, 60),
        (28, 50, 38, 60),
        (45, 50, 55, 60),
        (65, 50, 75, 60),
    ):
        expected = before.crop(box)
        assert expected.getextrema()[0] < 128
        assert filtered.crop(box).tobytes() == expected.tobytes()
    assert filtered.crop((15, 50, 25, 60)).getextrema() == (255, 255)
    assert render(False).tobytes() == unfiltered.tobytes()
    assert '--remove-vectors has no effect' not in caplog.text


def test_remove_vectors_on_scan_grid(outdir):
    # At 72 DPI the requested width rounds to 1001, within the scan tolerance.
    scan = Image.new('1', (1000, 24), 255)
    scan.paste(0, (200, 8, 201, 16))
    src = _scan_pdf(outdir / 'scan.pdf', scan, (1001, 24))
    with pikepdf.Pdf.open(src, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        page.Contents = pdf.make_stream(
            page.Contents.read_bytes() + b' 10 4 10 16 re f'
        )
        pdf.save(src)

    out = outdir / 'out.png'
    options = _options('--rasterizer', 'pypdfium')
    for filter_vector in (False, True):
        _rasterize(
            options, src, out, raster_device='pngmono', filter_vector=filter_vector
        )
        with Image.open(out) as image:
            assert image.size == scan.size
            if filter_vector:
                assert image.tobytes() == scan.tobytes()
            else:
                assert image.getpixel((15, 12)) == 0


def test_remove_vectors_only_changes_ocr_image(monkeypatch, outdir):
    from ocrmypdf._pipelines import _common

    monkeypatch.setattr('ocrmypdf._exec.ghostscript.available', lambda: False)
    src = outdir / 'path.pdf'
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(100, 80))
        page.Contents = pdf.make_stream(b'10 10 60 50 re f')
        pdf.save(src)

    create_ocr_image = _common.create_ocr_image
    ocr_darkest = []

    def record_ocr_image(*args, **kwargs):
        path = create_ocr_image(*args, **kwargs)
        with Image.open(path) as image:
            ocr_darkest.append(image.convert('L').getextrema()[0])
        return path

    monkeypatch.setattr(_common, 'create_ocr_image', record_ocr_image)
    visible = []
    for remove_vectors in (False, True):
        output = check_ocrmypdf(
            src,
            outdir / f'output-{remove_vectors}.pdf',
            '--jobs',
            '1',
            '--force-ocr',
            '--output-type',
            'pdf',
            '--optimize',
            '0',
            '--plugin',
            'tests/plugins/tesseract_noop.py',
            '--remove-vectors' if remove_vectors else None,
        )
        with (
            closing(pypdfium.pdfium.PdfDocument(output)) as pdf,
            closing(pdf[0]) as page,
            closing(page.render()) as bitmap,
        ):
            visible.append(bitmap.to_pil().convert('L'))

    assert ocr_darkest == [0, 255]
    assert visible[0].getextrema()[0] == 0
    assert _differing_pixels(*visible) == 0


@pytest.mark.parametrize(
    'deskew,clean_flag,remove_vectors',
    [
        pytest.param(True, None, True, id='deskew-remove-vectors'),
        pytest.param(False, '--clean-final', True, id='clean-final-remove-vectors'),
        pytest.param(True, '--clean', False, id='deskew-clean-ocr-only'),
    ],
)
def test_separate_preprocessed_images(
    monkeypatch, outdir, deskew, clean_flag, remove_vectors
):
    from ocrmypdf._exec import unpaper
    from ocrmypdf._pipelines import _common

    scan = Image.new('1', (96, 80), 255)
    scan.paste(0, (62, 28, 82, 52))
    src = _scan_pdf(outdir / 'scan.pdf', scan, scan.size)
    with pikepdf.Pdf.open(src, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        page.Contents = pdf.make_stream(
            page.Contents.read_bytes() + b' 10 28 20 24 re f'
        )
        pdf.save(src)

    # Simulate cleaning so the test isolates which files each pass reads and writes.
    monkeypatch.setattr(unpaper, 'version', lambda: Version('7.0.0'))
    monkeypatch.setattr(
        unpaper, 'clean', lambda src, dst, **kwargs: shutil.copyfile(src, dst)
    )

    measured = []
    angle = 12.0

    def get_deskew(path, options):
        measured.append(path)
        return angle if len(measured) == 1 else -angle

    monkeypatch.setattr(
        tesseract_noop.NoopOcrEngine, 'get_deskew', staticmethod(get_deskew)
    )
    make_images = _common.make_intermediate_images

    def sample(image, x):
        return image.convert('L').getpixel((image.width * x // 96, image.height // 2))

    def check_images(page_context, orientation_correction):
        images = make_images(page_context, orientation_correction)
        assert images.visible_image is not None
        with (
            Image.open(images.visible_image) as visible,
            Image.open(images.ocr_image) as ocr,
        ):
            assert sample(visible, 20) == 0
            assert sample(ocr, 20) == (255 if remove_vectors else 0)
            assert sample(visible, 72) == sample(ocr, 72) == 0
            assert images.visible_image != images.ocr_image
            if deskew:
                visible_raster = page_context.get_path('rasterize.png')
                ocr_raster = (
                    page_context.get_path('rasterize_ocr.png')
                    if remove_vectors
                    else visible_raster
                )
                assert measured == [visible_raster]
                for actual, raster in ((visible, visible_raster), (ocr, ocr_raster)):
                    with Image.open(raster) as original:
                        expected = original.convert('RGB').rotate(
                            angle, resample=Image.Resampling.BICUBIC, fillcolor='white'
                        )
                    assert _differing_pixels(actual, expected) == 0
        return images

    monkeypatch.setattr(_common, 'make_intermediate_images', check_images)
    output = check_ocrmypdf(
        src,
        outdir / 'output.pdf',
        '--jobs',
        '1',
        '--force-ocr',
        '--rasterizer',
        'pypdfium',
        '--output-type',
        'pdf',
        '--optimize',
        '0',
        '--plugin',
        'tests.plugins.tesseract_noop',
        '--deskew' if deskew else None,
        clean_flag,
        '--remove-vectors' if remove_vectors else None,
    )
    with (
        closing(pypdfium.pdfium.PdfDocument(output)) as pdf,
        closing(pdf[0]) as page,
        closing(page.render()) as bitmap,
    ):
        assert sample(bitmap.to_pil(), 20) == 0


def test_remove_vectors_reports_pdfium_failure(monkeypatch, outdir):
    src = _vector_filter_pdf(outdir / 'objects.pdf', 0)
    out = outdir / 'out.png'
    raw = pypdfium.pdfium.raw
    monkeypatch.setattr(raw, 'FPDFPageObj_SetIsActive', lambda obj, active: 0)
    with pytest.raises(pypdfium.pdfium.PdfiumError, match='deactivate a vector'):
        _rasterize(_options('--rasterizer', 'pypdfium'), src, out, filter_vector=True)
    assert not out.exists()
