# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import struct
from unittest.mock import patch

import img2pdf
import pikepdf
import pypdfium2
import pytest
from PIL import (
    ExifTags,
    Image,
    ImageChops,
    ImageCms,
    ImageDraw,
    ImageOps,
    TiffImagePlugin,
)

import ocrmypdf

from .conftest import check_ocrmypdf, run_ocrmypdf_api

# pylint: disable=redefined-outer-name


@pytest.fixture
def baiona(resources):
    return Image.open(resources / 'baiona_gray.png')


def test_image_to_pdf(resources, outpdf):
    check_ocrmypdf(
        resources / 'crom.png',
        outpdf,
        '--image-dpi',
        '200',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )


def test_no_dpi_info(caplog, baiona, outdir, no_outpdf):
    im = baiona
    assert 'dpi' not in im.info
    input_image = outdir / 'baiona_no_dpi.png'
    im.save(input_image)

    rc = run_ocrmypdf_api(input_image, no_outpdf)
    assert rc == ocrmypdf.ExitCode.input_file
    assert "--image-dpi" in caplog.text


def test_dpi_not_credible(caplog, baiona, outdir, no_outpdf):
    im = baiona
    assert 'dpi' not in im.info
    input_image = outdir / 'baiona_no_dpi.png'
    im.save(input_image, dpi=(30, 30))

    rc = run_ocrmypdf_api(input_image, no_outpdf)
    assert rc == ocrmypdf.ExitCode.input_file
    assert "not credible" in caplog.text


def test_cmyk_no_icc(caplog, resources, no_outpdf):
    rc = run_ocrmypdf_api(resources / 'baiona_cmyk.jpg', no_outpdf)
    assert rc == ocrmypdf.ExitCode.input_file
    assert "no ICC profile" in caplog.text


SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()


@pytest.fixture
def cmyk_profile(resources):
    with pikepdf.open(resources / 'cmyk.pdf') as pdf:
        return pdf.pages[0].Resources.ColorSpace.DefaultCMYK[1].read_bytes()


@pytest.mark.parametrize('suffix', ['.jpg', '.tif'])
def test_cmyk_with_icc(resources, outdir, outpdf, cmyk_profile, suffix):
    input_image = (outdir / 'cmyk_icc').with_suffix(suffix)
    with Image.open(resources / 'baiona_cmyk.jpg') as im:
        im.save(input_image, dpi=(200, 200), icc_profile=cmyk_profile)

    check_ocrmypdf(
        input_image,
        outpdf,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        (image,) = pdf.pages[0].get_images().values()
        assert image.ColorSpace[0] == '/ICCBased'
        assert image.ColorSpace[1].read_bytes() == cmyk_profile


@pytest.mark.parametrize(
    'icc_profile, message',
    [
        (SRGB_PROFILE, "ICC profile for RGB, not CMYK"),
        (b'not a profile', "unreadable ICC profile"),
    ],
    ids=['rgb', 'unreadable'],
)
def test_cmyk_unusable_icc(caplog, resources, outdir, no_outpdf, icc_profile, message):
    input_image = outdir / 'cmyk.jpg'
    with Image.open(resources / 'baiona_cmyk.jpg') as im:
        im.save(input_image, dpi=(200, 200), icc_profile=icc_profile)

    rc = run_ocrmypdf_api(input_image, no_outpdf)
    assert rc == ocrmypdf.ExitCode.input_file
    assert message in caplog.text


def test_cmyk_incomplete_icc(caplog, resources, outdir, no_outpdf, cmyk_profile):
    input_image = outdir / 'cmyk.jpg'
    with Image.open(resources / 'baiona_cmyk.jpg') as im:
        im.save(input_image, dpi=(200, 200), icc_profile=cmyk_profile)
    # Each APP2 marker ends with its number and the total number of markers
    data = input_image.read_bytes()
    marker = data.index(b'ICC_PROFILE\0') + len(b'ICC_PROFILE\0')
    input_image.write_bytes(data[: marker + 1] + b'\xff' + data[marker + 2 :])
    with Image.open(input_image) as im:
        assert im.info['icc_profile'] is None

    rc = run_ocrmypdf_api(input_image, no_outpdf)
    assert rc == ocrmypdf.ExitCode.input_file
    assert "no ICC profile" in caplog.text


def _save_tiff(output_file, *pages):
    """Save a TIFF from (image, ICC profile or None) pairs."""
    images = []
    for im, icc_profile in pages:
        image = im.copy()
        image.info = {'icc_profile': icc_profile} if icc_profile else {}
        images.append(image)
    images[0].save(output_file, dpi=(200, 200), save_all=True, append_images=images[1:])


@pytest.mark.parametrize('first_mode', ['CMYK', 'RGB'])
@pytest.mark.parametrize(
    'icc_profile, message',
    [
        (SRGB_PROFILE, "page 2 of the input image has an ICC profile for RGB"),
        (b'not a profile', "page 2 of the input image has an unreadable ICC profile"),
    ],
    ids=['rgb', 'unreadable'],
)
def test_cmyk_unusable_icc_on_second_page(
    caplog, resources, outdir, no_outpdf, cmyk_profile, first_mode, icc_profile, message
):
    input_image = outdir / 'pages.tif'
    with Image.open(resources / 'baiona_cmyk.jpg') as im:
        first_profile = cmyk_profile if first_mode == 'CMYK' else SRGB_PROFILE
        _save_tiff(
            input_image, (im.convert(first_mode), first_profile), (im, icc_profile)
        )

    rc = run_ocrmypdf_api(input_image, no_outpdf, '--output-type', 'pdfa')
    assert rc == ocrmypdf.ExitCode.input_file
    assert message in caplog.text
    assert not no_outpdf.exists()


def test_cmyk_second_page_without_icc(resources, outdir, outpdf, cmyk_profile):
    input_image = outdir / 'pages.tif'
    with Image.open(resources / 'baiona_cmyk.jpg') as im:
        _save_tiff(input_image, (im, cmyk_profile), (im, None))
    with Image.open(input_image) as im:
        im.seek(1)
        assert TiffImagePlugin.ICCPROFILE not in im.tag_v2

    check_ocrmypdf(
        input_image,
        outpdf,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert len(pdf.pages) == 2
        for page in pdf.pages:
            (image,) = page.get_images().values()
            assert image.ColorSpace[1].read_bytes() == cmyk_profile


@pytest.mark.parametrize('suffix', ['.png', '.gif'])
@pytest.mark.parametrize('colors', [2, 3, 16, 17, 200])
def test_palette_with_transparency(outdir, outpdf, suffix, colors):
    # Bars of different colors on a transparent background, drawn at 1 px = 1 pt
    im = Image.new('P', (400, 200), 0)
    im.putpalette([255, 255, 255] + [n % 128 for n in range(3 * (colors - 1))])
    draw = ImageDraw.Draw(im)
    for n in range(1, colors):
        draw.rectangle((2 * n - 2, 50, 2 * n - 1, 150), fill=n)
    input_image = (outdir / 'palette').with_suffix(suffix)
    im.save(input_image, dpi=(72, 72), transparency=0)
    with Image.open(input_image) as saved:
        assert saved.mode == 'P'
        assert saved.info['transparency'] == 0

    check_ocrmypdf(
        input_image,
        outpdf,
        '--image-dpi',
        '72',
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    with pypdfium2.PdfDocument(outpdf) as pdf:
        page = pdf[0].render().to_pil().convert('RGB')
    assert page.size == im.size
    difference = ImageChops.difference(page, im.convert('RGB'))
    assert max(high for _low, high in difference.getextrema()) <= 2


def test_palette_with_transparency_and_icc(outdir, outpdf):
    # img2pdf creates no soft mask for a palette image that has an ICC profile
    im = Image.new('P', (400, 200), 0)
    im.putpalette([255, 255, 255, 0, 0, 0])
    ImageDraw.Draw(im).rectangle((50, 50, 150, 150), fill=1)
    input_image = outdir / 'palette.png'
    im.save(input_image, dpi=(72, 72), transparency=0, icc_profile=SRGB_PROFILE)

    check_ocrmypdf(
        input_image,
        outpdf,
        '--image-dpi',
        '72',
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    with pypdfium2.PdfDocument(outpdf) as pdf:
        page = pdf[0].render().to_pil().convert('RGB')
    assert page.size == im.size
    difference = ImageChops.difference(page, im.convert('RGB'))
    assert max(high for _low, high in difference.getextrema()) <= 2


def _tiff_page(orientation, mode='L', dpi=(72, 72)):
    """Make a page without symmetry, and its settings for a TIFF."""
    im = Image.new('L', (400, 200), 255)
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, 60, 30), fill=0)
    draw.rectangle((200, 100, 380, 120), fill=0)
    tags = {ExifTags.Base.Orientation: orientation}
    return im.convert(mode), dict(tiffinfo=tags, dpi=dpi)


def _upright(im, orientation):
    im = im.copy()
    im.getexif()[ExifTags.Base.Orientation] = orientation
    return ImageOps.exif_transpose(im)


def _convert_tiff(input_image, outpdf):
    """Convert a TIFF and return its pages, rendered at 72 dpi."""
    check_ocrmypdf(
        input_image,
        outpdf,
        '--output-type',
        'pdf',
        '--image-dpi',
        '72',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pypdfium2.PdfDocument(outpdf) as pdf:
        return [page.render().to_pil().convert('L') for page in pdf]


def _assert_same_image(actual, expected):
    assert actual.size == expected.size
    difference = ImageChops.difference(actual, expected.convert('L'))
    assert difference.getextrema()[1] <= 2


@pytest.mark.parametrize('orientation', range(2, 9))
def test_tiff_orientation(outdir, outpdf, orientation):
    im, settings = _tiff_page(orientation, 'RGB')
    input_image = outdir / 'turned.tif'
    im.save(input_image, compression='tiff_lzw', **settings)

    (page,) = _convert_tiff(input_image, outpdf)
    _assert_same_image(page, _upright(im, orientation))


@pytest.mark.parametrize(
    'mode, compression',
    [('1', 'group4'), ('1', 'group3'), ('L', None), ('L', 'tiff_lzw')],
)
def test_tiff_orientation_formats(outdir, outpdf, mode, compression):
    im, settings = _tiff_page(6, mode)
    input_image = outdir / 'turned.tif'
    im.save(input_image, compression=compression, **settings)

    (page,) = _convert_tiff(input_image, outpdf)
    _assert_same_image(page, _upright(im, 6))


def test_tiff_orientation_of_each_page(outdir, outpdf):
    images = []
    for orientation in (1, 6, 3):
        im, settings = _tiff_page(orientation)
        im.encoderinfo = settings
        images.append(im)
    input_image = outdir / 'pages.tif'
    images[0].save(input_image, save_all=True, append_images=images[1:], dpi=(72, 72))
    with Image.open(input_image) as saved:
        saved.seek(1)
        assert saved.getexif()[ExifTags.Base.Orientation] == 6

    pages = _convert_tiff(input_image, outpdf)
    assert len(pages) == 3
    for page, im, orientation in zip(pages, images, (1, 6, 3), strict=True):
        _assert_same_image(page, _upright(im, orientation))


def test_tiff_orientation_nonsquare_resolution(outdir, outpdf):
    im, settings = _tiff_page(6, dpi=(200, 100))
    input_image = outdir / 'fax.tif'
    im.save(input_image, compression='tiff_lzw', **settings)

    check_ocrmypdf(
        input_image,
        outpdf,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        # 400 pixels at 200 dpi and 200 pixels at 100 dpi are both 2 inches
        assert pdf.pages[0].mediabox[2:] == pytest.approx([144, 144], abs=0.1)


def _gray_ramp():
    """Make a page without symmetry, with every level of gray."""
    im = Image.linear_gradient('L').resize((400, 200))
    ImageDraw.Draw(im).rectangle((0, 0, 60, 30), fill=255)
    return im


def _save_deep_tiff(output_file, *pages):
    """Save uncompressed pages, given as their size, pixels and tags."""
    data = bytearray(b'II*\0\0\0\0\0')
    link = 4
    for (width, height), pixels, tags in pages:
        bits = tags[ExifTags.Base.BitsPerSample]
        values = {
            ExifTags.Base.ImageWidth: [width],
            ExifTags.Base.ImageLength: [height],
            ExifTags.Base.Compression: [1],
            ExifTags.Base.PhotometricInterpretation: [1],
            ExifTags.Base.StripOffsets: [len(data)],
            ExifTags.Base.SamplesPerPixel: [len(bits)],
            ExifTags.Base.RowsPerStrip: [height],
            ExifTags.Base.StripByteCounts: [len(pixels)],
        } | tags
        data += pixels
        entries = b''
        for tag, items in sorted(values.items()):
            value = struct.pack(f'<{len(items)}I', *items)
            if len(items) > 1:
                offset = len(data)
                data += value
                value = struct.pack('<I', offset)
            entries += struct.pack('<HHI', tag, 4, len(items)) + value
        data[link : link + 4] = struct.pack('<I', len(data))
        data += struct.pack('<H', len(values)) + entries
        link = len(data)
        data += bytes(4)
    output_file.write_bytes(data)


def _pixels(im, format_, scale):
    samples = im.tobytes()
    return struct.pack(f'<{len(samples)}{format_}', *(n * scale for n in samples))


def _pack_12_bits(im):
    """Pack pairs of 12-bit pixels in 3 bytes, with white as 4095."""
    values = [round(n * 4095 / 255) for n in im.tobytes()]
    return b''.join(
        (high << 12 | low).to_bytes(3, 'big')
        for high, low in zip(values[::2], values[1::2], strict=True)
    )


@pytest.mark.parametrize(
    'make_pixels, tags',
    [
        pytest.param(lambda im: _pixels(im, 'H', 257), {}, id='16-bit'),
        pytest.param(
            lambda im: _pixels(ImageOps.invert(im), 'H', 257),
            {ExifTags.Base.PhotometricInterpretation: [0]},
            id='white-is-zero',
        ),
        pytest.param(_pack_12_bits, {ExifTags.Base.BitsPerSample: [12]}, id='12-bit'),
        pytest.param(
            lambda im: _pixels(im.convert('RGB'), 'H', 257),
            {
                ExifTags.Base.BitsPerSample: [16, 16, 16],
                ExifTags.Base.PhotometricInterpretation: [2],
            },
            id='color',
        ),
    ],
)
@pytest.mark.parametrize('orientation', [1, 6])
def test_deep_tiff(outdir, outpdf, make_pixels, tags, orientation):
    im = _gray_ramp()
    tags = {
        ExifTags.Base.BitsPerSample: [16],
        ExifTags.Base.Orientation: [orientation],
    } | tags
    input_image = outdir / 'deep.tif'
    _save_deep_tiff(input_image, (im.size, make_pixels(im), tags))

    (page,) = _convert_tiff(input_image, outpdf)
    _assert_same_image(page, _upright(im, orientation))


def test_deep_tiff_keeps_gray_levels(outdir, outpdf):
    im = _gray_ramp()
    pixels = _pixels(im, 'H', 257)
    input_image = outdir / 'pages.tif'
    _save_deep_tiff(
        input_image,
        (im.size, im.tobytes(), {ExifTags.Base.BitsPerSample: [8]}),
        (im.size, pixels, {ExifTags.Base.BitsPerSample: [16]}),
    )

    pages = _convert_tiff(input_image, outpdf)
    assert len(pages) == 2
    for page in pages:
        _assert_same_image(page, im)
    with pikepdf.open(outpdf) as pdf:
        (image,) = pdf.pages[1].get_images().values()
        assert image.BitsPerComponent == 16
        # PDF stores the high byte of a pixel first
        assert image.read_bytes() == struct.pack(
            f'>{len(pixels) // 2}H', *struct.unpack(f'<{len(pixels) // 2}H', pixels)
        )


def test_deep_jpeg2000(outdir, outpdf):
    im = _gray_ramp()
    input_image = outdir / 'deep.jp2'
    Image.frombytes('I;16', im.size, _pixels(im, 'H', 257)).save(input_image)

    (page,) = _convert_tiff(input_image, outpdf)
    _assert_same_image(page, im)


@pytest.mark.parametrize(
    'format_, scale, sample_format',
    [('I', 257, 1), ('h', 128, 2), ('f', 1 / 255, 3)],
)
def test_tiff_without_range(caplog, outdir, no_outpdf, format_, scale, sample_format):
    im = _gray_ramp()
    input_image = outdir / 'data.tif'
    tags = {
        ExifTags.Base.BitsPerSample: [8 * struct.calcsize(format_)],
        ExifTags.Base.SampleFormat: [sample_format],
    }
    _save_deep_tiff(input_image, (im.size, _pixels(im, format_, scale), tags))

    rc = run_ocrmypdf_api(input_image, no_outpdf, '--image-dpi', '72')
    assert rc == ocrmypdf.ExitCode.input_file
    assert 'Convert the image to 8 bits per channel first' in caplog.text


def test_deep_tiff_with_separate_channels(caplog, outdir, no_outpdf):
    # Pillow reads the wrong pixels from these files
    im = _gray_ramp()
    input_image = outdir / 'planar.tif'
    channel = _pixels(im, 'H', 257)
    tags = {
        ExifTags.Base.BitsPerSample: [16, 16, 16],
        ExifTags.Base.PhotometricInterpretation: [2],
        ExifTags.Base.PlanarConfiguration: [2],
        ExifTags.Base.StripByteCounts: [len(channel)] * 3,
        # The pixels of the first page start after the header of 8 bytes
        ExifTags.Base.StripOffsets: [8 + n * len(channel) for n in range(3)],
    }
    _save_deep_tiff(input_image, (im.size, channel * 3, tags))

    rc = run_ocrmypdf_api(input_image, no_outpdf, '--image-dpi', '72')
    assert rc == ocrmypdf.ExitCode.input_file
    assert 'Convert the image to 8 bits per channel first' in caplog.text


def test_img2pdf_fails(resources, no_outpdf):
    with patch(
        'ocrmypdf._pipeline.img2pdf.convert', side_effect=img2pdf.ImageOpenError()
    ) as mock:
        rc = run_ocrmypdf_api(
            resources / 'baiona_gray.png', no_outpdf, '--image-dpi', '200'
        )
        assert rc == ocrmypdf.ExitCode.input_file
        mock.assert_called()


@pytest.mark.xfail(reason="remove background disabled")
def test_jpeg_in_jpeg_out(resources, outpdf):
    check_ocrmypdf(
        resources / 'baiona_color.jpg',
        outpdf,
        '--image-dpi',
        '100',
        '--output-type',
        'pdf',  # specifically check pdf because Ghostscript may convert to JPEG
        '--remove-background',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert (
            next(iter(pdf.pages[0].get_images().values())).Filter
            == pikepdf.Name.DCTDecode
        )
