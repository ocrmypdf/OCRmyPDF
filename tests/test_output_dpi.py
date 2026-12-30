# SPDX-FileCopyrightText: 2026 Sviatoslav Barbutsa
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

from io import BytesIO

import img2pdf
import pikepdf
import pypdfium2
import pytest
from pdfminer.high_level import extract_text
from pdfminer.layout import LAParams
from PIL import Image
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

import ocrmypdf
from ocrmypdf._options import OcrOptions
from ocrmypdf._output_dpi import downsample_output_images
from ocrmypdf.helpers import IMG2PDF_KWARGS

from .conftest import check_ocrmypdf

PDF_OPTIONS = (
    '--output-type',
    'pdf',
    '-O0',
    '--plugin',
    'tests/plugins/tesseract_noop.py',
)


@pytest.mark.parametrize(
    ('args', 'first_image_size'),
    [
        ([], (1200, 600)),
        (['--output-dpi', '1200'], (1200, 600)),
        (['--output-dpi', '300'], (600, 300)),
    ],
)
def test_output_dpi_preserves_ocr_resolution(
    args, first_image_size, tmp_path, outpdf, monkeypatch
):
    source = tmp_path / 'scans.pdf'
    canvas = Canvas(str(source), pagesize=(2 * inch, inch))
    for dpi in (600, 150):
        image = ImageReader(Image.new('L', (2 * dpi, dpi), 128))
        canvas.drawImage(image, 0, 0, width=2 * inch, height=inch)
        canvas.showPage()
    canvas.save()

    log = tmp_path / 'ocr-inputs.txt'
    monkeypatch.setenv('OCRMYPDF_TEST_OCR_IMAGE_LOG', str(log))
    check_ocrmypdf(
        source,
        outpdf,
        *PDF_OPTIONS,
        '--jobs',
        '1',
        '--plugin',
        'tests/plugins/ocr_image_recorder.py',
        *args,
    )

    ocr_sizes = [
        tuple(map(int, line.split()[:2])) for line in log.read_text().splitlines()
    ]
    assert ocr_sizes == [(1200, 600), (300, 150)]
    with pikepdf.open(outpdf) as result:
        assert len(result.pages) == 2
        for page, size in zip(
            result.pages, [first_image_size, (300, 150)], strict=True
        ):
            (image,) = page.get_images().values()
            assert pikepdf.PdfImage(image).size == size
            assert list(page.MediaBox) == [0, 0, 144, 72]


def test_shared_image_uses_largest_physical_placement(tmp_path, outpdf):
    source = tmp_path / 'shared.pdf'
    buffer = BytesIO()
    canvas = Canvas(buffer, pagesize=(3 * inch, 2 * inch))
    canvas.beginForm('stamp')
    image = ImageReader(Image.new('RGB', (1200, 600), 'navy'))
    canvas.drawImage(image, 0, 0, width=inch, height=inch / 2)
    canvas.endForm()
    for label in ('First copy', 'Second copy'):
        canvas.drawString(10, 100, label)
        canvas.rect(10, 80, 60, 10)
        canvas.doForm('stamp')
        canvas.showPage()
    canvas.save()

    with pikepdf.open(buffer) as pdf:
        pdf.pages[1].UserUnit = 2
        pdf.pages[1].Rotate = 90
        pdf.save(source, min_version='1.6')

    ocrmypdf.ocr(
        source,
        outpdf,
        output_dpi=300,
        mode='skip',
        output_type='pdf',
        optimize=0,
        plugins=['tests/plugins/tesseract_noop.py'],
    )

    with pikepdf.open(outpdf) as result:
        for page in result.pages:
            (image,) = page.get_images().values()
            assert pikepdf.PdfImage(image).size == (600, 300)
            assert any(str(op) == 're' for _, op in pikepdf.parse_content_stream(page))
        assert result.pages[1].UserUnit == 2
        assert result.pages[1].Rotate == 90
    assert 'First copy' in extract_text(outpdf, page_numbers=[0])
    assert 'Second copy' in extract_text(
        outpdf, page_numbers=[1], laparams=LAParams(detect_vertical=True)
    )


@pytest.mark.parametrize('value', [0, -1])
def test_output_dpi_must_be_positive(value):
    with pytest.raises(
        ValueError, match=r'output_dpi\n.*Input should be greater than 0'
    ):
        OcrOptions(input_file='input.pdf', output_file='output.pdf', output_dpi=value)


@pytest.mark.parametrize('invert', [False, True])
def test_output_dpi_preserves_ccitt_polarity_and_thin_strokes(invert, tmp_path, outpdf):
    scan = Image.new('1', (600, 300), 1)
    scan.paste(0, (0, 0, 300, 300))
    scan.paste(0, (450, 0, 451, 300))
    tiff = BytesIO()
    scan.save(tiff, format='TIFF', compression='group4', dpi=(600, 600))

    source = tmp_path / 'fax.pdf'
    with pikepdf.open(
        BytesIO(img2pdf.convert(tiff.getvalue(), **IMG2PDF_KWARGS))
    ) as pdf:
        (image,) = pdf.pages[0].get_images().values()
        if invert:
            image.Decode = [1, 0]
        pdf.save(source)

    check_ocrmypdf(source, outpdf, *PDF_OPTIONS, '--output-dpi', '300')

    with pikepdf.open(outpdf) as pdf:
        (image,) = pdf.pages[0].get_images().values()
        assert pikepdf.PdfImage(image).size == (300, 150)
    with pypdfium2.PdfDocument(outpdf) as pdf:
        page = pdf[0].render(scale=300 / inch).to_pil().convert('L')
        ink, paper = (255, 0) if invert else (0, 255)
        assert page.getpixel((75, 75)) == ink
        assert page.getpixel((275, 75)) == paper
        # A one-pixel stroke in the scan is half a pixel wide at the output DPI.
        stroke = [page.getpixel((x, 75)) for x in range(222, 229)]
        assert any(0 < gray < 255 and abs(gray - paper) > 40 for gray in stroke)


def test_output_dpi_preserves_masks(resources, outpdf):
    def masked_images(path):
        with pikepdf.open(path) as pdf:
            return sorted(
                (obj.Width, obj.Height, obj.read_raw_bytes())
                for obj in pdf.objects
                if isinstance(obj, pikepdf.Stream)
                and obj.get('/Subtype') == pikepdf.Name.Image
                and (obj.get('/ImageMask') or '/Mask' in obj)
            )

    source = resources / 'masks.pdf'
    check_ocrmypdf(source, outpdf, *PDF_OPTIONS, '--output-dpi', '72')

    original = masked_images(source)
    assert len(original) == 3  # Two stencils and an image with an explicit mask.
    assert masked_images(outpdf) == original


def test_output_dpi_keeps_transparent_pixels(tmp_path, outpdf):
    source = tmp_path / 'alpha.pdf'
    canvas = Canvas(str(source), pagesize=(inch, inch / 2))
    canvas.setFillColorRGB(1, 0, 0)
    canvas.rect(0, 0, inch, inch / 2, fill=1, stroke=0)
    overlay = Image.new('RGBA', (600, 300), 'blue')
    overlay.paste((0, 0, 255, 0), (0, 0, 300, 300))
    canvas.drawImage(ImageReader(overlay), 0, 0, inch, inch / 2, mask='auto')
    canvas.save()

    check_ocrmypdf(source, outpdf, *PDF_OPTIONS, '--output-dpi', '300')

    with pypdfium2.PdfDocument(outpdf) as pdf:
        page = pdf[0].render().to_pil().convert('RGB')
        assert page.getpixel((18, 18)) == (255, 0, 0)
        assert page.getpixel((54, 18)) == (0, 0, 255)


def test_output_dpi_preserves_a_soft_mask_also_drawn_as_an_image(tmp_path, outpdf):
    buffer = BytesIO()
    canvas = Canvas(buffer, pagesize=(180, 108))
    stripes = (bytes(4) + b'\xff' * 4) * 36 * 144
    picture = Image.new('RGBA', (288, 144), 'red')
    picture.putalpha(Image.frombytes('L', picture.size, stripes))
    canvas.beginForm('picture')
    canvas.drawImage(ImageReader(picture), 0, 0, 144, 72, mask='auto')
    canvas.endForm()
    canvas.doForm('picture')
    canvas.drawImage(ImageReader(Image.new('RGB', picture.size, 'blue')), 150, 0, 18, 9)
    canvas.drawString(34, 96, 'Mask preview')
    canvas.save()

    source = tmp_path / 'shared-mask.pdf'
    with pikepdf.open(buffer) as pdf:
        page = pdf.pages[0]
        image = next(im for im in page.get_images().values() if '/SMask' in im)
        page.Resources.XObject.Preview = image.SMask
        page.contents_add(b'q 18 0 0 9 0 90 cm /Preview Do Q', prepend=True)
        pdf.save(source)

    check_ocrmypdf(source, outpdf, *PDF_OPTIONS, '--mode', 'skip', '--output-dpi', '72')

    with pikepdf.open(outpdf) as result:
        page = result.pages[0]
        images = page.get_images().values()
        image = next(im for im in images if '/SMask' in im)
        assert image.SMask.objgen == page.Resources.XObject.Preview.objgen
        assert pikepdf.PdfImage(image.SMask).size == (288, 144)
        assert image.SMask.read_bytes() == stripes
        assert any(pikepdf.PdfImage(im).size == (18, 9) for im in images)

    with pypdfium2.PdfDocument(outpdf) as pdf:
        rendered = pdf[0].render().to_pil().convert('RGB')
        assert {rendered.getpixel((x, 80)) for x in range(10, 18)} == {
            (255, 0, 0),
            (255, 255, 255),
        }


def test_output_dpi_preserves_packed_palette(tmp_path, outpdf):
    colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
    image = Image.new('P', (600, 300))
    image.putpalette([channel for color in colors for channel in color])
    for index in range(4):
        image.paste(index, (150 * index, 0, 150 * (index + 1), 300))
    source = tmp_path / 'palette.png'
    image.save(source, bits=2)

    check_ocrmypdf(
        source, outpdf, *PDF_OPTIONS, '--image-dpi', '600', '--output-dpi', '150'
    )

    with pikepdf.open(outpdf) as pdf:
        (stream,) = pdf.pages[0].get_images().values()
        assert pikepdf.PdfImage(stream).size == (150, 75)
        assert stream.BitsPerComponent == 2
    with pypdfium2.PdfDocument(outpdf) as pdf:
        page = pdf[0].render().to_pil().convert('RGB')
        assert [page.getpixel((x, 18)) for x in (9, 27, 45, 63)] == colors


@pytest.mark.parametrize('inverted_decode', [False, True])
def test_output_dpi_preserves_cmyk_jpeg_colors(inverted_decode, tmp_path, outpdf):
    scan = Image.new('CMYK', (360, 180), (255, 0, 0, 0))
    scan.paste((0, 240, 240, 0), (0, 0, 180, 180))
    jpeg = BytesIO()
    scan.save(jpeg, format='JPEG', dpi=(360, 360))

    source = tmp_path / 'cmyk.pdf'
    with pikepdf.open(
        BytesIO(img2pdf.convert(jpeg.getvalue(), **IMG2PDF_KWARGS))
    ) as pdf:
        (image,) = pdf.pages[0].get_images().values()
        if not inverted_decode:
            del image.Decode
        pdf.save(source)

    check_ocrmypdf(source, outpdf, *PDF_OPTIONS, '--output-dpi', '180')

    with pikepdf.open(outpdf) as pdf:
        (image,) = pdf.pages[0].get_images().values()
        assert pikepdf.PdfImage(image).size == (180, 90)
    with (
        pypdfium2.PdfDocument(source) as before,
        pypdfium2.PdfDocument(outpdf) as after,
    ):
        original = before[0].render().to_pil().convert('RGB')
        result = after[0].render().to_pil().convert('RGB')
        for point in ((18, 18), (54, 18)):
            assert result.getpixel(point) == pytest.approx(
                original.getpixel(point), abs=3
            )


@pytest.fixture
def stamped_pdf():
    buffer = BytesIO()
    canvas = Canvas(buffer, pagesize=(3 * inch, 3 * inch))
    for x, gray in ((0, 32), (inch, 200)):
        image = ImageReader(Image.new('L', (1200, 600), gray))
        canvas.drawImage(image, x, 0, width=inch / 2, height=inch / 4)
    canvas.drawString(10, 180, 'Stamped copy')
    canvas.save()

    with pikepdf.open(buffer) as pdf:
        page = pdf.pages[0]
        (name,), _ = pikepdf.parse_content_stream(page, operators='Do')[0]
        appearance = pdf.make_stream(b'q ' + name.unparse() + b' Do Q')
        appearance.Subtype = pikepdf.Name.Form
        appearance.BBox = [0, 0, 1, 1]
        appearance.Resources = pikepdf.Dictionary(
            XObject=pikepdf.Dictionary({str(name): page.Resources.XObject[name]})
        )
        page.Annots = [
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.Annot,
                    Subtype=pikepdf.Name.Stamp,
                    Rect=[0, 72, 144, 144],
                    F=4,
                    AP=pikepdf.Dictionary(N=appearance),
                )
            )
        ]
        yield pdf


@pytest.mark.parametrize('layout', ['direct', 'nested', 'inherited'])
def test_image_reused_in_stamp_keeps_appearance_resolution(
    stamped_pdf, layout, tmp_path, outpdf
):
    page = stamped_pdf.pages[0]
    if layout != 'direct':
        logo = page.Annots[0].AP.N
        if layout == 'inherited':
            del logo.Resources
        page.Annots[0].AP.N = stamped_pdf.make_stream(
            b'/Logo Do /Logo Do',
            Subtype=pikepdf.Name.Form,
            BBox=[0, 0, 1, 1],
            Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Logo=logo)),
        )
    source = tmp_path / 'stamp.pdf'
    stamped_pdf.save(source)

    check_ocrmypdf(
        source, outpdf, *PDF_OPTIONS, '--mode', 'skip', '--output-dpi', '300'
    )

    with pikepdf.open(outpdf) as pdf:
        page = pdf.pages[0]
        first, second = pikepdf.parse_content_stream(page, operators='Do')
        reused = page.Resources.XObject[first.operands[0]]
        page_only = page.Resources.XObject[second.operands[0]]
        assert pikepdf.PdfImage(reused).size == (1200, 600)
        assert pikepdf.PdfImage(page_only).size == (150, 75)


@pytest.mark.parametrize('problem', ['unreadable', 'missing_resource'])
def test_incomplete_stamp_preserves_its_images_only(stamped_pdf, problem):
    page = stamped_pdf.pages[0]
    appearance = page.Annots[0].AP.N
    if problem == 'unreadable':
        appearance.write(b'truncated flate stream', filter=pikepdf.Name.FlateDecode)
    else:
        appearance.write(b'/Missing Do ' + appearance.read_bytes())

    assert downsample_output_images(stamped_pdf, 300)

    first, second = pikepdf.parse_content_stream(page, operators='Do')
    reused = page.Resources.XObject[first.operands[0]]
    page_only = page.Resources.XObject[second.operands[0]]
    assert pikepdf.PdfImage(reused).size == (1200, 600)
    assert pikepdf.PdfImage(page_only).size == (150, 75)


@pytest.mark.parametrize('problem', ['color_transform', 'dimensions', 'unreadable'])
def test_unusable_jpeg_does_not_prevent_downsampling_other_pages(problem, caplog):
    jpeg = BytesIO()
    Image.new('RGB', (144, 144), 'blue').save(jpeg, format='JPEG', dpi=(144, 144))
    gray = BytesIO()
    Image.new('L', (144, 144), 200).save(gray, format='PNG', dpi=(144, 144))
    source = img2pdf.convert(jpeg.getvalue(), gray.getvalue(), **IMG2PDF_KWARGS)

    with pikepdf.open(BytesIO(source)) as pdf:
        (image,) = pdf.pages[0].get_images().values()
        if problem == 'color_transform':
            image.DecodeParms = pikepdf.Dictionary(ColorTransform=0)
        elif problem == 'dimensions':
            image.Width = 143
        else:
            image.write(b'truncated JPEG', filter=pikepdf.Name.DCTDecode)
        original_size = pikepdf.PdfImage(image).size
        original_bytes = image.read_raw_bytes()

        assert downsample_output_images(pdf, 72)

        assert pikepdf.PdfImage(image).size == original_size
        assert image.read_raw_bytes() == original_bytes
        (other_image,) = pdf.pages[1].get_images().values()
        assert pikepdf.PdfImage(other_image).size == (72, 72)
        if problem == 'unreadable':
            assert 'Could not downsample image' in caplog.text
