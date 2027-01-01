# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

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
