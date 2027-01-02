# SPDX-FileCopyrightText: 2025 James R. Barlow
# SPDX-FileCopyrightText: 2026 fernandogzp
# SPDX-License-Identifier: MPL-2.0
"""Built-in plugin to implement PDF page rasterization using pypdfium2."""

from __future__ import annotations

import logging
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import pypdfium2 as pdfium
else:
    try:
        import pypdfium2 as pdfium
    except ImportError:
        pdfium = None
from PIL import Image, ImageColor

from ocrmypdf import hookimpl
from ocrmypdf.exceptions import MissingDependencyError
from ocrmypdf.helpers import Resolution

log = logging.getLogger(__name__)

# pypdfium2/PDFium is not thread-safe. All calls to the library must be serialized.
# See: https://pypdfium2.readthedocs.io/en/stable/python_api.html#incompatibility-with-threading
# When using process-based parallelism (use_threads=False), each process has its own
# pdfium instance, so locking is not needed across processes.
_pdfium_lock = threading.Lock()

#: Raster devices that produce a 1-bit image.
_MONO_DEVICES = ('pngmono', 'pngmonod')

#: How far, as a fraction of each dimension, the pixel grid of a page-filling
#: scan may differ from the requested raster size for the page to be rendered on
#: the scan's own grid instead. Scans whose two resolutions differ by rounding,
#: such as 149.96 by 150.02 dpi, are within it; a scan with pixels that are
#: really not square is not, since steps after this one take one resolution
#: for both directions.
_SCAN_GRID_TOLERANCE = 0.002


@hookimpl
def check_options(options):
    """Check that pypdfium2 is available if explicitly requested."""
    if options.rasterizer == 'pypdfium' and pdfium is None:
        raise MissingDependencyError(
            "The --rasterizer pypdfium option requires the pypdfium2 package. "
            "Install it with: pip install pypdfium2"
        )


def _open_pdf_document(input_file: Path):
    """Open a PDF document using pypdfium2."""
    assert pdfium is not None, "pypdfium2 must be available to call this function"
    return pdfium.PdfDocument(input_file)


def _init_forms(pdf) -> None:
    """Enable drawing of form fields, which PDFium otherwise omits.

    This must be called before any page is loaded.
    """
    # pypdfium2 warns that an XFA form needs a special build of PDFium, but we
    # only want the form's ordinary fields, which any build can draw.
    pdfium_log = logging.getLogger('pypdfium2')
    loggers = [pdfium_log] + [
        logger
        for name, logger in logging.root.manager.loggerDict.items()
        if name.startswith('pypdfium2.') and isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        logger.addFilter(_not_xfa_message)
    try:
        pdf.init_forms()
    finally:
        for logger in loggers:
            logger.removeFilter(_not_xfa_message)


def _not_xfa_message(record: logging.LogRecord) -> bool:
    return 'XFA' not in record.getMessage()


def _expand_cropbox_to_mediabox(page) -> None:
    """Set the page's CropBox to its MediaBox so PDFium renders the full page.

    PDFium renders to the CropBox by default. Negative ``crop`` values to
    ``render()`` are not supported and only pad the output canvas without
    expanding the rendered area — content outside the CropBox is clipped.
    The supported approach is to widen the CropBox in memory before rendering.
    The document is never saved back to disk, so this mutation is local.
    See https://github.com/ocrmypdf/OCRmyPDF/issues/1685.
    """
    mediabox = page.get_mediabox()  # (left, bottom, right, top)
    page.set_cropbox(*mediabox)


@dataclass(frozen=True, slots=True)
class _RenderedBitmap:
    """A rendered page, and the size in pixels it is expected to have."""

    bitmap: pdfium.PdfBitmap
    expected_width: int
    expected_height: int
    #: Ratio of the bitmap's true resolution to the requested one, which is not
    #: 1 when the page was rendered on a scan's own pixel grid.
    dpi_scale_x: float = 1.0
    dpi_scale_y: float = 1.0


@dataclass(frozen=True, slots=True)
class _PixelSize:
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class _OutputImage:
    """An image ready to save, and the format to save it in."""

    image: Image.Image
    format_name: Literal['PNG', 'TIFF', 'JPEG']


def _scan_grid(page: pdfium.PdfPage) -> _PixelSize | None:
    """Return the pixel grid of a single image that fills the rendered page.

    The grid is given in the page's displayed orientation. Returns None unless
    the page holds exactly one image, drawn directly on the page without
    rotation or skew, whose edges lie within half a pixel of the page edges.
    """
    images = list(page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,)))
    if len(images) != 1 or images[0].level != 0:
        return None
    image = images[0]
    width_px, height_px = image.get_px_size()
    if not width_px or not height_px:
        return None
    m = image.get_matrix()
    scale = abs(m.a) + abs(m.b) + abs(m.c) + abs(m.d)
    if abs(m.b) + abs(m.c) <= 1e-6 * scale:
        columns, rows = width_px, height_px
        span_x, span_y = abs(m.a), abs(m.d)
    elif abs(m.a) + abs(m.d) <= 1e-6 * scale:
        # The image is turned a quarter turn on the page.
        columns, rows = height_px, width_px
        span_x, span_y = abs(m.c), abs(m.b)
    else:
        return None

    tol_x, tol_y = span_x / columns / 2, span_y / rows / 2
    image_box = image.get_bounds()  # (left, bottom, right, top)
    page_box = page.get_bbox()
    tolerances = (tol_x, tol_y, tol_x, tol_y)
    if any(
        abs(edge - page_edge) > tol
        for edge, page_edge, tol in zip(image_box, page_box, tolerances, strict=True)
    ):
        return None

    if page.get_rotation() % 180 == 90:
        columns, rows = rows, columns
    return _PixelSize(columns, rows)


def _deactivate_vectors(page: pdfium.PdfPage) -> None:
    """Hide paths and shadings in page content for this render."""
    raw = pdfium.raw
    containers = [(page, raw.FPDFPage_CountObjects, raw.FPDFPage_GetObject)]
    while containers:
        parent, count_objects, get_object = containers.pop()
        count = count_objects(parent)
        if count < 0:
            raise pdfium.PdfiumError(
                "Failed to count page objects while filtering vectors"
            )
        for index in range(count):
            obj = get_object(parent, index)
            if not obj:
                raise pdfium.PdfiumError(
                    "Failed to read a page object while filtering vectors"
                )
            kind = raw.FPDFPageObj_GetType(obj)
            if kind == raw.FPDF_PAGEOBJ_FORM:
                # Visit each invocation, including repeated uses of the same form.
                containers.append(
                    (obj, raw.FPDFFormObj_CountObjects, raw.FPDFFormObj_GetObject)
                )
            elif kind in (
                raw.FPDF_PAGEOBJ_PATH,
                raw.FPDF_PAGEOBJ_SHADING,
            ) and not raw.FPDFPageObj_SetIsActive(obj, False):
                raise pdfium.PdfiumError("Failed to deactivate a vector page object")


def _render_to_size(page: pdfium.PdfPage, size: _PixelSize) -> pdfium.PdfBitmap:
    """Render a page in grayscale, stretched to exactly ``size`` pixels.

    PdfPage.render() takes a single scale for both directions, so it cannot hit a
    grid whose resolution differs slightly in x and y. Image smoothing is off:
    with the image's pixels landing one to one on the bitmap's, there is nothing
    to smooth.
    """
    flags = (
        pdfium.raw.FPDF_GRAYSCALE
        | pdfium.raw.FPDF_ANNOT
        | pdfium.raw.FPDF_RENDER_NO_SMOOTHIMAGE
    )
    bitmap = pdfium.PdfBitmap.new_native(
        size.width, size.height, format=pdfium.raw.FPDFBitmap_Gray
    )
    bitmap.fill_rect((255, 255, 255, 255), 0, 0, size.width, size.height)
    # The page's own rotation was already set, so render without more.
    render_args = (bitmap, page, 0, 0, size.width, size.height, 0, flags)
    pdfium.raw.FPDF_RenderPageBitmap(*render_args)
    if page.formenv:
        pdfium.raw.FPDF_FFLDraw(page.formenv, *render_args)
    return bitmap


def _render_page_to_bitmap(
    page: pdfium.PdfPage,
    raster_device: str,
    raster_dpi: Resolution,
    rotation: int | None,
    use_cropbox: bool,
) -> _RenderedBitmap:
    """Render a PDF page to a bitmap."""
    # Round DPI to match Ghostscript's precision
    raster_dpi = raster_dpi.round(6)

    # Default (use_cropbox=False) renders MediaBox for consistency with
    # Ghostscript, so the expected size must be measured after widening the box
    if not use_cropbox:
        _expand_cropbox_to_mediabox(page)

    # Get page dimensions BEFORE applying rotation
    page_width_pts, page_height_pts = page.get_size()

    # Calculate expected output dimensions using separate x/y DPI
    exact_width = page_width_pts * raster_dpi.x / 72.0
    exact_height = page_height_pts * raster_dpi.y / 72.0
    expected_width = int(round(exact_width))
    expected_height = int(round(exact_height))

    # Calculate the scale factor based on DPI
    # pypdfium2 uses points (72 DPI) as base unit
    scale = raster_dpi.to_scalar() / 72.0

    # Apply rotation if specified
    if rotation:
        # pypdfium2 rotation is in degrees, same as our input
        # we track rotation in CCW, and pypdfium2 expects CW, so negate
        page.set_rotation((page.get_rotation() - rotation) % 360)
        # When rotation is 90 or 270, dimensions are swapped in output
        if rotation % 180 == 90:
            expected_width, expected_height = expected_height, expected_width
            exact_width, exact_height = exact_height, exact_width

    mono = raster_device.lower() in _MONO_DEVICES
    if mono:
        # A 1-bit page holds only 1-bit images, typically one page-filling scan.
        # When the requested size is within a hair of the scan's own pixel grid,
        # render on that grid: resampling by a fraction of a pixel and then
        # thresholding back to 1-bit breaks thin strokes, while rendering one
        # to one reproduces the scan exactly. Oversampling, a minimum DPI or an
        # image that does not fill the page asks for a different size, and
        # takes the ordinary path below.
        grid = _scan_grid(page)
        if (
            grid is not None
            and abs(grid.width - expected_width)
            <= _SCAN_GRID_TOLERANCE * expected_width
            and abs(grid.height - expected_height)
            <= _SCAN_GRID_TOLERANCE * expected_height
        ):
            log.debug(
                "Rendering 1-bit page on its scan's pixel grid, %dx%d instead of %dx%d",
                grid.width,
                grid.height,
                expected_width,
                expected_height,
            )
            return _RenderedBitmap(
                _render_to_size(page, grid),
                grid.width,
                grid.height,
                dpi_scale_x=grid.width / exact_width,
                dpi_scale_y=grid.height / exact_height,
            )

    # Render the page to a bitmap
    # The scale parameter controls the resolution
    # Render in grayscale for mono and gray devices (better input for 1-bit conversion)
    grayscale = mono or raster_device.lower() in ('pnggray', 'jpeggray')

    bitmap = page.render(
        scale=scale,
        rotation=0,  # We already set rotation on the page
        may_draw_forms=True,
        draw_annots=True,
        grayscale=grayscale,
        # A 1-bit page's images are 1-bit, so smoothing them only adds gray that
        # thresholding turns back into ragged strokes. Without smoothing, PDFium
        # samples the nearest image pixel, as Ghostscript does.
        no_smoothimage=mono,
    )
    return _RenderedBitmap(bitmap, expected_width, expected_height)


# PIL image mode to build from each PDFium bitmap format. PDFium hands back
# little-endian pixels, so its BGR* formats are read with a matching raw decoder.
_BITMAP_MODE_TO_PIL = {
    'L': 'L',
    'BGR': 'RGB',
    'RGB': 'RGB',
    'BGRA': 'RGBA',
    'RGBA': 'RGBA',
    'BGRX': 'RGBX',
    'RGBX': 'RGBX',
}


def _bitmap_to_pil(
    bitmap: pdfium.PdfBitmap,
    expected_width: int | None,
    expected_height: int | None,
) -> Image.Image:
    """Copy a PDFium bitmap into a PIL image, trimming any rounding overshoot.

    PDFium's rendered size can exceed the size implied by the page dimensions and
    DPI by a pixel or two of rounding. Trimming while the pixels are copied out of
    PDFium is free -- the raw decoder walks the buffer a row at a time, so a
    narrower width just skips the tail of each row and a shorter height stops
    early. Correcting the size after the fact would instead allocate a third
    full-page buffer alongside the bitmap and the image copied out of it, which on
    a large page costs hundreds of megabytes.

    The returned image always owns its pixels. ``PdfBitmap.to_pil()`` lets PIL
    alias the bitmap's buffer for some formats -- grayscale renders among them --
    and PDFium frees that buffer when the bitmap is closed, so the caller must be
    able to close the bitmap without invalidating the image.
    """
    width, height = bitmap.width, bitmap.height
    if expected_width and expected_height:
        # Only trim overshoot; a shortfall is padded later, once the mode is known.
        if 0 < width - expected_width <= 2:
            width = expected_width
        if 0 < height - expected_height <= 2:
            height = expected_height

    mode = _BITMAP_MODE_TO_PIL.get(bitmap.mode)
    if mode is None:
        # Unrecognized format: let pypdfium2 work it out, and copy so that we own
        # the pixels even if it handed back a view on the bitmap's buffer.
        return bitmap.to_pil().copy()

    # frombytes() copies, unlike frombuffer(), which may alias bitmap.buffer.
    return Image.frombytes(
        mode, (width, height), bitmap.buffer, 'raw', bitmap.mode, bitmap.stride, 1
    )


def _white(mode: str) -> int | tuple[int, ...]:
    """Return the value that represents white in the given PIL mode."""
    if mode == '1':
        return 1
    if mode in ('L', 'P'):
        return 255
    if mode == 'RGB':
        return (255, 255, 255)
    if mode == 'RGBA':
        return (255, 255, 255, 255)
    return ImageColor.getcolor('white', mode)


def _fit_to_size(image: Image.Image, width: int, height: int) -> Image.Image:
    """Crop or white-pad an image to exactly ``width`` x ``height``.

    PDFium's rendered size can disagree with the size implied by the page
    dimensions and DPI by a pixel or two of rounding. Resampling the whole image
    to erase that discrepancy costs a full extra buffer plus a scratch buffer for
    the resampling filter -- on a 35 megapixel page that is hundreds of megabytes
    of peak memory, and it softens every pixel in the image to correct an error of
    a few thousandths of an inch. Copying the pixels into a canvas of the exact
    size crops the excess and pads any shortfall with white instead, leaving the
    pixels that survive untouched.
    """
    canvas = Image.new(image.mode, (width, height), _white(image.mode))
    if image.palette is not None:
        canvas.putpalette(image.palette)
    canvas.paste(image, (0, 0))  # paste clips whatever falls outside the canvas
    canvas.info = image.info.copy()
    return canvas


def _process_image_for_output(
    pil_image: Image.Image,
    raster_device: str,
    raster_dpi: Resolution,
    page_dpi: Resolution | None,
    stop_on_soft_error: bool,
    expected_width: int | None = None,
    expected_height: int | None = None,
) -> _OutputImage:
    """Process PIL image for output format and set DPI metadata."""
    # Correct dimensions if slightly off (within 2 pixels tolerance)
    if expected_width and expected_height:
        actual_width, actual_height = pil_image.width, pil_image.height
        width_diff = abs(actual_width - expected_width)
        height_diff = abs(actual_height - expected_height)

        # Only adjust if off by small amount (1-2 pixels)
        if (width_diff <= 2 and height_diff <= 2) and (
            width_diff > 0 or height_diff > 0
        ):
            log.debug(
                f"Adjusting rendered dimensions from "
                f"{actual_width}x{actual_height} to expected "
                f"{expected_width}x{expected_height}"
            )
            pil_image = _fit_to_size(pil_image, expected_width, expected_height)

    # Set the DPI metadata if page_dpi is specified
    if page_dpi:
        # PIL expects DPI as a tuple
        dpi_tuple = (float(page_dpi.x), float(page_dpi.y))
        pil_image.info['dpi'] = dpi_tuple
    else:
        # Use the raster DPI
        dpi_tuple = (float(raster_dpi.x), float(raster_dpi.y))
        pil_image.info['dpi'] = dpi_tuple

    # Convert image mode to match raster_device
    # This ensures pypdfium output matches Ghostscript's native device output
    raster_device_lower = raster_device.lower()

    if raster_device_lower in _MONO_DEVICES:
        # Convert to 1-bit black and white (matches Ghostscript pngmono/pngmonod).
        # These devices are chosen only for pages whose images are all 1-bit, so
        # any gray in the render comes from smoothing, not from the page.
        # Threshold it: error diffusion would scatter it into dots that break
        # thin strokes.
        if pil_image.mode != '1':
            if pil_image.mode not in ('L', '1'):
                pil_image = pil_image.convert('L')
            pil_image = pil_image.convert('1', dither=Image.Dither.NONE)
    elif raster_device_lower in ('pnggray', 'jpeggray'):
        # Convert to 8-bit grayscale
        if pil_image.mode not in ('L', '1'):
            pil_image = pil_image.convert('L')
    elif raster_device_lower == 'png256':
        # Convert to 8-bit indexed color (256 colors)
        if pil_image.mode != 'P':
            if pil_image.mode not in ('RGB', 'RGBA'):
                pil_image = pil_image.convert('RGB')
            pil_image = pil_image.quantize(colors=256)
    elif raster_device_lower in ('png16m', 'jpeg'):
        # Convert to RGB
        if pil_image.mode == 'RGBA':
            background = Image.new('RGB', pil_image.size, (255, 255, 255))
            background.paste(pil_image, mask=pil_image.split()[-1])
            pil_image = background
        elif pil_image.mode not in ('RGB',):
            pil_image = pil_image.convert('RGB')
    # pngalpha: keep RGBA as-is

    # Determine output format based on raster_device
    png_devices = (
        'png',
        'pngmono',
        'pngmonod',
        'pnggray',
        'png256',
        'png16m',
        'pngalpha',
    )
    format_name: Literal['PNG', 'TIFF', 'JPEG']
    if raster_device_lower in png_devices:
        format_name = 'PNG'
    elif raster_device_lower in ('jpeg', 'jpeggray', 'jpg'):
        format_name = 'JPEG'
    elif raster_device_lower in ('tiff', 'tif'):
        format_name = 'TIFF'
    else:
        # Default to PNG for unknown formats
        format_name = 'PNG'
        if stop_on_soft_error:
            raise ValueError(f"Unsupported raster device: {raster_device}")
        else:
            log.warning(f"Unsupported raster device {raster_device}, using PNG")

    return _OutputImage(pil_image, format_name)


def _save_image(pil_image: Image.Image, output_file: Path, format_name: str) -> None:
    """Save PIL image to file with appropriate DPI metadata."""
    save_kwargs = {}
    if (
        format_name in ('PNG', 'TIFF')
        and 'dpi' in pil_image.info
        or format_name == 'JPEG'
        and 'dpi' in pil_image.info
    ):
        save_kwargs['dpi'] = pil_image.info['dpi']

    pil_image.save(output_file, format=format_name, **save_kwargs)


@hookimpl
def rasterize_pdf_page(
    input_file: Path,
    output_file: Path,
    raster_device: str,
    raster_dpi: Resolution,
    pageno: int,
    page_dpi: Resolution | None,
    rotation: int | None,
    filter_vector: bool,
    stop_on_soft_error: bool,
    options,
    use_cropbox: bool,
) -> Path | None:
    """Rasterize a single page of a PDF file using pypdfium2.

    Returns None if pypdfium2 is not available or if the user has selected
    a different rasterizer, allowing Ghostscript to be used.
    """
    # Check if user explicitly requested a different rasterizer
    if options is not None and options.rasterizer == 'ghostscript':
        return None  # Let Ghostscript handle it

    if pdfium is None:
        return None  # Fall back to Ghostscript

    log.debug("Rasterizing page %d with the pypdfium2 rasterizer", pageno)

    # Acquire lock to ensure thread-safe access to pypdfium2
    with (
        _pdfium_lock,
        closing(_open_pdf_document(input_file)) as pdf,
    ):
        try:
            _init_forms(pdf)
        except pdfium.PdfiumError as e:
            log.warning("Form fields on page %d cannot be drawn: %s", pageno, e)
        with closing(pdf[pageno - 1]) as page:
            if filter_vector:
                # Only images determine scan-grid eligibility. Hiding paths
                # and shadings in memory works for both bitmap renderers.
                _deactivate_vectors(page)
            # Render the page to a bitmap. PDFium ignores /UserUnit and measures the
            # page in user units, so it needs page_dpi, the resolution per user unit.
            rendered = _render_page_to_bitmap(
                page, raster_device, page_dpi or raster_dpi, rotation, use_cropbox
            )
            with closing(rendered.bitmap):
                # Convert to PIL Image, which must own its pixels because closing the
                # bitmap frees the buffer PIL would otherwise alias.
                pil_image = _bitmap_to_pil(
                    rendered.bitmap, rendered.expected_width, rendered.expected_height
                )

    if rendered.dpi_scale_x != 1.0 or rendered.dpi_scale_y != 1.0:
        # Record the resolution of the scan's grid that was rendered, so that
        # what is found in the image maps back onto the page exactly.
        raster_dpi = Resolution(
            raster_dpi.x * rendered.dpi_scale_x, raster_dpi.y * rendered.dpi_scale_y
        )
        if page_dpi:
            page_dpi = Resolution(
                page_dpi.x * rendered.dpi_scale_x, page_dpi.y * rendered.dpi_scale_y
            )

    # Process and save image outside the lock (PIL operations are thread-safe)
    output = _process_image_for_output(
        pil_image,
        raster_device,
        raster_dpi,
        page_dpi,
        stop_on_soft_error,
        rendered.expected_width,
        rendered.expected_height,
    )

    _save_image(output.image, output_file, output.format_name)

    return output_file
