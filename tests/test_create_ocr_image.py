# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for create_ocr_image, especially when it can avoid re-encoding."""

from __future__ import annotations

from types import SimpleNamespace

import pikepdf
import pytest
from pikepdf import Dictionary, Name
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from ocrmypdf._jobcontext import PageContext, PdfContext
from ocrmypdf._options import OcrOptions, ProcessingMode
from ocrmypdf._pipeline import create_ocr_image
from ocrmypdf._pipelines import _common
from ocrmypdf.api import setup_plugin_infrastructure
from ocrmypdf.pdfinfo import PdfInfo

# Pillow reads PNG text chunks but only writes the ones it is handed, so a chunk
# that survives into the OCR image proves the raster file was passed through, and
# one that disappears proves it was decoded and written back out. Unlike
# comparing inodes, this reads the same on Windows, where safe_symlink() copies.
MARKER = 'ocrmypdf-test-provenance'


def is_passed_through(path) -> bool:
    """Report whether this file is the raster itself rather than a re-encoding."""
    with Image.open(path) as im:
        return im.info.get(MARKER) == 'raster'


@pytest.fixture
def raster(tmp_path):
    """A page image of the kind rasterize() produces."""
    path = tmp_path / 'rasterize.png'
    pnginfo = PngInfo()
    pnginfo.add_text(MARKER, 'raster')
    # Black, so that a white mask rectangle is detectable.
    Image.new('RGB', (300, 400), 'black').save(
        path, dpi=(150.0, 150.0), pnginfo=pnginfo
    )
    return path


def make_context(tmp_path, *, textareas=(), mode=ProcessingMode.skip, filter_ocr_image):
    """Build the smallest context create_ocr_image needs."""
    return SimpleNamespace(
        options=SimpleNamespace(
            mode=mode,
            is_force_mode=mode
            in (ProcessingMode.force, ProcessingMode.force_ocr_no_links),
            max_ocr_image_mpixels=None,
        ),
        pageinfo=SimpleNamespace(
            images=[],
            has_vector=True,
            get_textareas=lambda visible, corrupt: iter(textareas),
        ),
        plugin_manager=SimpleNamespace(filter_ocr_image=filter_ocr_image),
        get_path=lambda name: tmp_path / name,
    )


def test_passes_the_raster_through_when_nothing_changes(tmp_path, raster):
    """No masking and no filtering means the raster already is the OCR image."""
    ctx = make_context(tmp_path, filter_ocr_image=lambda page, image: None)

    out = create_ocr_image(raster, ctx)

    assert is_passed_through(out), "should reuse the raster, not re-encode it"
    assert out.read_bytes() == raster.read_bytes()


def test_grayscale_when_only_text_or_annotations_are_in_color(tmp_path, raster):
    ctx = make_context(tmp_path, filter_ocr_image=lambda page, image: None)
    ctx.pageinfo.has_vector = False

    with Image.open(create_ocr_image(raster, ctx)) as im:
        assert im.mode == 'L'


def test_reencodes_when_a_text_area_is_masked(tmp_path, raster):
    ctx = make_context(
        tmp_path,
        textareas=[(10, 10, 50, 50)],
        mode=ProcessingMode.redo,
        filter_ocr_image=lambda page, image: None,
    )

    out = create_ocr_image(raster, ctx)

    assert not is_passed_through(out)
    with Image.open(out) as im:
        # 150 dpi means PDF points scale by 150/72, and y is measured from the
        # bottom, so the box at (10, 10, 50, 50) pt covers roughly x 21..104,
        # y 296..379 in pixels.
        assert im.getpixel((60, 340)) == (255, 255, 255), "text area not blanked"
        assert im.getpixel((200, 50)) == (0, 0, 0), "blanked outside the text area"


def test_reencodes_when_a_plugin_replaces_the_image(tmp_path, raster):
    def replace(page, image):
        return image.convert('L')

    ctx = make_context(tmp_path, filter_ocr_image=replace)

    out = create_ocr_image(raster, ctx)

    assert not is_passed_through(out)
    with Image.open(out) as im:
        assert im.mode == 'L'


def test_reencodes_when_a_plugin_reads_the_image(tmp_path, raster):
    """A filter that inspects pixels and returns the same object still decodes."""
    seen = []

    def inspect(page, image):
        seen.append(image.getpixel((0, 0)))
        return image

    ctx = make_context(tmp_path, filter_ocr_image=inspect)

    out = create_ocr_image(raster, ctx)

    assert seen, "the filter should have run"
    assert not is_passed_through(out), (
        "decoding the image means we can no longer prove the file is unchanged"
    )


@pytest.mark.parametrize('page_rotate', [0, 90])
@pytest.mark.parametrize('correction', [0, 90, 180, 270])
def test_redo_masks_visible_text_on_a_page_turned_upright(
    tmp_path, monkeypatch, page_rotate, correction
):
    """The mask turns with the page when --rotate-pages corrects its orientation."""
    # White text on black, so that the text and its white mask are both the only
    # pixels that are not black
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(200, 300))
        page.Rotate = page_rotate
        page.Resources = Dictionary(
            Font=Dictionary(
                F1=Dictionary(
                    Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica
                )
            )
        )
        page.Contents = pdf.make_stream(
            b'0 g 0 0 200 300 re f BT 1 g /F1 20 Tf 30 50 Td (HHHH) Tj ET'
        )
        pdf.save(tmp_path / 'in.pdf')

    options = OcrOptions(
        input_file=tmp_path / 'in.pdf',
        output_file=tmp_path / 'out.pdf',
        mode=ProcessingMode.redo,
        rotate_pages=True,
        rasterizer='pypdfium',
    )
    pdfinfo = PdfInfo(tmp_path / 'in.pdf', detailed_analysis=True, max_workers=1)
    context = PdfContext(
        options, tmp_path, tmp_path / 'in.pdf', pdfinfo, setup_plugin_infrastructure([])
    )
    monkeypatch.setattr(
        _common, 'get_orientation_correction', lambda preview, page_context: correction
    )

    page_context = PageContext(context, 0)
    images = _common.process_page(page_context)

    with (
        Image.open(page_context.get_path('rasterize.png')) as before,
        Image.open(images.ocr_image) as after,
    ):
        text = before.convert('L').getbbox()
        mask = after.convert('L').getbbox()
        five_points = 5 / 72 * after.info['dpi'][0]
    assert mask == pytest.approx(text, abs=five_points)
