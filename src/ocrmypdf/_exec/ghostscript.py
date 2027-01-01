# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 fernandogzp
# SPDX-License-Identifier: MPL-2.0

"""Interface to Ghostscript executable."""

from __future__ import annotations

import logging
import os
import re
from collections import deque
from dataclasses import dataclass
from os import fspath
from pathlib import Path
from subprocess import PIPE, CalledProcessError

from packaging.version import Version
from PIL import Image, UnidentifiedImageError

from ocrmypdf._exec._probe import ToolProbe
from ocrmypdf.exceptions import (
    ColorConversionNeededError,
    InputFileError,
    SubprocessOutputError,
)
from ocrmypdf.helpers import Resolution
from ocrmypdf.pluginspec import GhostscriptRasterDevice
from ocrmypdf.subprocess import run, run_polling_stderr

COLOR_CONVERSION_STRATEGIES = frozenset(
    [
        'CMYK',
        'Gray',
        'LeaveColorUnchanged',
        'RGB',
        'UseDeviceIndependentColor',
    ]
)
# Ghostscript executable - gswin32c is not supported
GS = 'gswin64c' if os.name == 'nt' else 'gs'

# Ghostscript 10.6.0 truncates passthrough JPEG data by 1-15 bytes, dropping the
# EOI marker and damaging the image (Ghostscript bug 708956). Fixed upstream on
# 2025-12-05 and released in 10.07.0, so the workarounds apply to this range only.
GS_JPEG_TRUNCATION_FIRST = Version('10.6.0')
GS_JPEG_TRUNCATION_FIXED = Version('10.7.0')

# Ghostscript 10.05.0 through 10.06.x drop ToUnicode entries that expand to more
# than one UTF-16 code unit from composite fonts, so a ligature ("fi") or an
# Indic conjunct glyph loses its Unicode mapping in the PDF/A output
# (Ghostscript bug 709030). Fixed upstream on 2026-01-15, released in 10.07.0.
GS_TOUNICODE_MULTICHAR_FIRST = Version('10.5.0')
GS_TOUNICODE_MULTICHAR_FIXED = Version('10.7.0')

# Since 10.05.0, pdfwrite does not end a clipping path set by text (text rendering
# modes 4 to 7) at the end of the page, so the next page can come out blank. Not
# fixed upstream as of 10.08.1 and the development version of 2026-12-19.
GS_TEXT_CLIP_FIRST = Version('10.5.0')

# OcrOptions.extra_attrs key set when Ghostscript actually generated the PDF/A.
# The truncation workarounds are only warranted when Ghostscript touched the file.
GS_GENERATED_PDFA = '_ghostscript_generated_pdfa'


log = logging.getLogger(__name__)


class DuplicateFilter(logging.Filter):
    """Filter out duplicate log messages.

    A context window of default 5 messages is used to determine if a message is a
    duplicate. This is because some Ghostscript messages are word wrapped.
    """

    def __init__(self, logger: logging.Logger, context_window=5):
        self.window: deque[str] = deque([], maxlen=context_window)
        self.logger = logger
        self.levelno = logging.DEBUG
        self.count = 0

    def filter(self, record):
        if record.msg in self.window:
            self.count += 1
            self.levelno = record.levelno
            return False
        else:
            if self.count >= 1:
                rep_msg = f"(suppressed {self.count} repeated lines)"
                self.count = 0  # Avoid infinite recursion
                self.logger.log(self.levelno, rep_msg)
                self.window.clear()
            self.window.append(record.msg)
            return True


PROBE = ToolProbe(program=GS)
version = PROBE.version
available = PROBE.available


def jpeg_truncation_bug(gs_version: Version | None = None) -> bool:
    """Is the installed Ghostscript affected by the JPEG passthrough truncation bug?

    Args:
        gs_version: Version to test, or None to probe the installed Ghostscript.
    """
    if gs_version is None:
        gs_version = version()
    return GS_JPEG_TRUNCATION_FIRST <= gs_version < GS_JPEG_TRUNCATION_FIXED


def tounicode_multichar_bug(gs_version: Version | None = None) -> bool:
    """Does this Ghostscript drop multi-character ToUnicode entries in pdfwrite?

    Args:
        gs_version: Version to test, or None to probe the installed Ghostscript.
    """
    if gs_version is None:
        gs_version = version()
    return GS_TOUNICODE_MULTICHAR_FIRST <= gs_version < GS_TOUNICODE_MULTICHAR_FIXED


def text_clip_bug(gs_version: Version | None = None) -> bool:
    """Does this Ghostscript let a clip set by text affect the next page?

    Args:
        gs_version: Version to test, or None to probe the installed Ghostscript.
    """
    if gs_version is None:
        gs_version = version()
    return gs_version >= GS_TEXT_CLIP_FIRST


def _ensure_log_filter_installed() -> None:
    """Idempotently attach the duplicate-suppressing filter to the GS logger.

    Called at the top of each work function so the filter is present in the
    main process *and* in any subprocess worker that calls Ghostscript.
    """
    if not any(isinstance(f, DuplicateFilter) for f in log.filters):
        log.addFilter(DuplicateFilter(log))


def _gs_error_reported(stream) -> bool:
    match = re.search(r'error', stream, flags=re.IGNORECASE)
    return bool(match)


# Ghostscript 10 reports the font file it substitutes for a missing font;
# Ghostscript 9 reports the name of the substitute
_RE_GS10_FONT_LOADED = re.compile(
    r'^Loading font (?P<requested>.+?) \(or substitute\) from (?P<substitute>.+)$',
    re.MULTILINE,
)
_RE_GS9_FONT_SUBSTITUTED = re.compile(
    r'^Substituting font (?P<substitute>\S+) for (?P<requested>.+)\.$',
    re.MULTILINE,
)
_RE_BOLD = re.compile(r'bold|black|heavy', re.IGNORECASE)
_RE_ITALIC = re.compile(r'italic|oblique', re.IGNORECASE)
# Names such as n019004l, used by old URW font files, say nothing about style
_RE_URW_FILE_NAME = re.compile(r'^[a-z]\d{6}l$')


@dataclass(frozen=True, slots=True)
class StyleLostSubstitution:
    """A font substitution that lost the bold or italic style of the original."""

    requested: str
    substitute: str
    lost_style: str


def find_style_lost_substitutions(stderr: str) -> list[StyleLostSubstitution]:
    """Find substitute fonts that lack the bold or italic style of the original.

    PDF/A requires embedded fonts, so Ghostscript substitutes one of its own
    fonts for each font the input does not embed. The substitute should have
    the style the font's name asks for, such as ``Verdana,Bold``, but some
    Ghostscript versions pick a regular face for font families their Fontmap
    does not know, and the output silently loses the styling.

    Args:
        stderr: Ghostscript's output.

    Returns:
        Each substitution that lost bold, italic or both, in order of
        appearance.
    """
    matches = sorted(
        [
            *_RE_GS10_FONT_LOADED.finditer(stderr),
            *_RE_GS9_FONT_SUBSTITUTED.finditer(stderr),
        ],
        key=lambda m: m.start(),
    )
    found: list[StyleLostSubstitution] = []
    for match in matches:
        requested = match['requested'].strip()
        # Ghostscript 9.5x ends the message with a period
        substitute = Path(match['substitute'].strip().rstrip('.')).stem
        if _RE_URW_FILE_NAME.match(substitute):
            continue
        lost = []
        if _RE_BOLD.search(requested) and not _RE_BOLD.search(substitute):
            lost.append('bold')
        if _RE_ITALIC.search(requested) and not _RE_ITALIC.search(substitute):
            lost.append('italic')
        if lost:
            found.append(
                StyleLostSubstitution(requested, substitute, ' and '.join(lost))
            )
    return found


def _warn_style_lost_substitutions(stderr: str) -> None:
    lost = find_style_lost_substitutions(stderr)
    if not lost:
        return
    details = ', '.join(
        f"{sub.requested} (replaced by {sub.substitute}, {sub.lost_style} lost)"
        for sub in lost
    )
    log.warning(
        f"Ghostscript substituted fonts without the style of the original, so "
        f"the output loses that styling: {details}. Use `--output-type pdf` to "
        "keep the original fonts, or embed the fonts in the input file."
    )


def _gs_devicen_reported(stream) -> bool:
    """Did Ghostscript warn about a DeviceN with inappropriate alternate?

    If so, we need the user to select a color conversion, or the resulting PDF will
    not present correctly in some PDF viewers.
    """
    match = re.search(
        r'DeviceN.*inappropriate alternate',
        stream,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    return bool(match)


def rasterize_pdf(
    input_file: Path,
    output_file: Path,
    *,
    raster_device: GhostscriptRasterDevice,
    raster_dpi: Resolution,
    pageno: int = 1,
    page_dpi: Resolution | None = None,
    rotation: int | None = None,
    filter_vector: bool = False,
    stop_on_error: bool = False,
    use_cropbox: bool = False,
):
    """Rasterize one page of a PDF at resolution raster_dpi in canvas units.

    Args:
        input_file: The PDF file to rasterize.
        output_file: The file to write the rasterized PDF to.
        raster_device: The Ghostscript raster device to use to rasterize the PDF.
        raster_dpi: Resolution in dots per inch at which to rasterize page.
        pageno: Page number to rasterize (beginning at page 1).
        page_dpi: Resolution, overriding output image DPI.
        rotation: Cardinal angle, clockwise, to rotate page.
        filter_vector: If True, remove vector graphics objects.
        stop_on_error: If True, stop rasterizing on the first error.
        use_cropbox: If True, rasterize the CropBox instead of MediaBox.
            Default is False (use MediaBox).
    """
    _ensure_log_filter_installed()
    raster_dpi = raster_dpi.round(6)
    if not page_dpi:
        page_dpi = raster_dpi

    # Ghostscript may fail with very low DPI values (below 10). If the requested
    # DPI is too low, use a minimum of 10 DPI and resize the output afterward.
    MIN_RASTER_DPI = 10
    needs_low_dpi_resize = (
        raster_dpi.x < MIN_RASTER_DPI or raster_dpi.y < MIN_RASTER_DPI
    )
    if needs_low_dpi_resize:
        effective_dpi = Resolution(
            max(raster_dpi.x, MIN_RASTER_DPI), max(raster_dpi.y, MIN_RASTER_DPI)
        )
    else:
        effective_dpi = raster_dpi

    # Anti-alias text and vector graphics when rendering to a contone device.
    # Ghostscript 10.x renders aliased glyphs that OCR frequently misreads as
    # extra word breaks; anti-aliasing empirically improves OCR accuracy on the
    # Ghostscript path, especially for small fonts at moderate DPI (#1439).
    # The 1-bit mono devices do not accept alpha bits (older Ghostscript
    # rejects them) and pngmonod performs its own anti-aliased downscaling.
    # -dGraphicsAlphaBits makes Ghostscript draw the vectors that -dFILTERVECTOR
    # should leave out, so vectors are not anti-aliased when filtering them.
    mono_devices = (GhostscriptRasterDevice.PNGMONO, GhostscriptRasterDevice.PNGMONOD)
    antialias_args = []
    if raster_device not in mono_devices:
        antialias_args = ['-dTextAlphaBits=4']
        if not filter_vector:
            antialias_args.append('-dGraphicsAlphaBits=4')

    args_gs = (
        [
            GS,
            '-dSAFER',
            '-dBATCH',
            '-dNOPAUSE',
            '-dInterpolateControl=-1',
            f'-sDEVICE={raster_device}',
            f'-dFirstPage={pageno}',
            f'-dLastPage={pageno}',
            f'-r{effective_dpi.x:f}x{effective_dpi.y:f}',
        ]
        + antialias_args
        + (['-dUseCropBox'] if use_cropbox else [])
        + (['-dFILTERVECTOR'] if filter_vector else [])
        + (['-dPDFSTOPONERROR'] if stop_on_error else [])
        + [
            '-o',
            fspath(output_file),
            '-sstdout=%stderr',  # Literal %s, not string interpolation
            '-dAutoRotatePages=/None',  # Probably has no effect on raster
            '-f',
            fspath(input_file),
        ]
    )

    try:
        p = run(args_gs, stdout=PIPE, stderr=PIPE, check=True)
    except CalledProcessError as e:
        log.error(e.stderr.decode(errors='replace'))
        Path(output_file).unlink(missing_ok=True)
        raise SubprocessOutputError("Ghostscript rasterizing failed") from e

    stderr = p.stderr.decode(errors='replace')
    if _gs_error_reported(stderr):
        log.error(stderr)
        if stop_on_error and "recoverable image error" in stderr:
            Path(output_file).unlink(missing_ok=True)
            raise InputFileError(
                "Ghostscript rasterizing failed. The input file contains errors that "
                "cause PDF viewers to interpret it differently and incorrectly. "
                "Try using --continue-on-soft-render-error and manually inspect the "
                "input and output files to check for visual differences or errors."
            )

    try:
        im: Image.Image
        with Image.open(output_file) as im:
            if needs_low_dpi_resize:
                # Resize to the dimensions that would have resulted from the
                # original low DPI request
                scale_x = raster_dpi.x / effective_dpi.x
                scale_y = raster_dpi.y / effective_dpi.y
                new_size = (
                    max(1, int(round(im.width * scale_x))),
                    max(1, int(round(im.height * scale_y))),
                )
                im = im.resize(new_size, Image.Resampling.LANCZOS)
            if rotation is not None:
                log.debug("Rotating output by %i", rotation)
                # rotation is a clockwise angle and Image.ROTATE_* is
                # counterclockwise so this cancels out the rotation
                if rotation == 90:
                    im = im.transpose(Image.Transpose.ROTATE_90)
                elif rotation == 180:
                    im = im.transpose(Image.Transpose.ROTATE_180)
                elif rotation == 270:
                    im = im.transpose(Image.Transpose.ROTATE_270)
                if rotation % 180 == 90:
                    page_dpi = page_dpi.flip_axis()
            im.save(output_file, dpi=page_dpi)
    except UnidentifiedImageError:
        log.error(
            f"Ghostscript (using {raster_device} at {raster_dpi} dpi) produced "
            "an invalid page image file."
        )
        raise
    except OSError as e:
        log.error(
            f"Ghostscript (using {raster_device} at {raster_dpi} dpi) produced "
            "an invalid page image file."
        )
        raise UnidentifiedImageError() from e


class GhostscriptFollower:
    """Parses the output of Ghostscript and uses it to update the progress bar."""

    re_process = re.compile(r"Processing pages \d+ through (\d+).")
    re_page = re.compile(r"Page (\d+)")

    def __init__(self, progressbar_class):
        self.count = 0
        self.progressbar_class = progressbar_class
        self.progressbar = None

    def __enter__(self):
        # We can't actually set up the progressbar here, because we don't know
        # how many pages there are until the first __call__() happens. So we
        # do it in __call__().
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.progressbar:
            return self.progressbar.__exit__(exc_type, exc_value, traceback)
        return False

    def __call__(self, line):
        if not self.progressbar_class:
            return
        if not self.progressbar:
            m = self.re_process.match(line.strip())
            if m:
                self.count = int(m.group(1))
                self.progressbar = self.progressbar_class(
                    total=self.count, desc="PDF/A conversion", unit='page'
                )
                # Now that we know the count, we can set up the progressbar.
                self.progressbar.__enter__()
        else:
            if self.re_page.match(line.strip()):
                self.progressbar.update()


def generate_pdfa(
    pdf_pages,
    output_file: Path,
    *,
    compression: str,
    color_conversion_strategy: str,
    jpeg_quality: int | None = None,
    jpeg_maxdpi: int | None = None,
    pdf_version: str = '1.5',
    pdfa_part: str = '2',
    progressbar_class=None,
    stop_on_error: bool = False,
    subset_fonts: bool = False,
):
    _ensure_log_filter_installed()
    # Ghostscript's compression is all or nothing. We can either force all images
    # to JPEG, force all to Flate/PNG, or let it decide how to encode the images.
    # In most case it's best to let it decide.
    compression_args = []
    if compression == 'jpeg':
        compression_args = [
            "-dAutoFilterColorImages=false",
            "-dColorImageFilter=/DCTEncode",
            "-dAutoFilterGrayImages=false",
            "-dGrayImageFilter=/DCTEncode",
        ]
    elif compression == 'lossless':
        compression_args = [
            # Re-encoding an existing JPEG with a lossless codec only inflates
            # its size: the lossy data is already baked in, so there is nothing
            # to gain. Pass JPEGs through untouched and apply lossless (Flate)
            # encoding only to images that are not already JPEG.
            "-dPassThroughJPEGImages=true",
            "-dAutoFilterColorImages=false",
            "-dColorImageFilter=/FlateEncode",
            "-dAutoFilterGrayImages=false",
            "-dGrayImageFilter=/FlateEncode",
        ]
    else:
        compression_args = [
            "-dAutoFilterColorImages=true",
            "-dAutoFilterGrayImages=true",
        ]

    gs_version = version()
    if gs_version == Version('9.56.0'):
        # 9.56.0 breaks our OCR, should be fixed in 9.56.1
        # https://bugs.ghostscript.com/show_bug.cgi?id=705187
        compression_args.append('-dNEWPDF=false')

    if os.name == 'nt':
        # Windows has lots of fatal "permission denied" errors
        stop_on_error = False

    # `-dJPEGQ=N` tells Ghostscript to use a JPEG quality of N, IF it decides
    # to transcode an image to JPEG. When there are existing JPEG images,
    # Ghostscript uses passthrough mode, so the quality level is not changed.
    # OCRmyPDF's optimizer separately uses the `--jpeg-quality` command line
    # option to potentially re-encode JPEG images, regardless of whether
    # Ghostscript decided to transcode them to JPEG or not.
    # `jpeg_quality=0` is meaningful to Ghostscript (maximum compression), so
    # only fall back to the default when the value is None.
    effective_jpeg_quality = jpeg_quality if jpeg_quality is not None else 95

    # Downsampling images is a blunt-force way to reduce file size and almost
    # always degrades quality more than lowering JPEG quality at the original
    # resolution. We expose this for users with very specific needs (e.g.
    # producing very small files for screen-only viewing); the optimizer is
    # usually a better choice.
    downsample_args: list[str] = []
    if jpeg_maxdpi is not None:
        downsample_args = [
            "-dDownsampleColorImages=true",
            "-dColorImageDownsampleThreshold=1.0",
            "-dDownsampleGrayImages=true",
            "-dGrayImageDownsampleThreshold=1.0",
            "-dDownsampleMonoImages=true",
            "-dMonoImageDownsampleThreshold=1.0",
            f"-dColorImageResolution={jpeg_maxdpi}",
            f"-dGrayImageResolution={jpeg_maxdpi}",
            f"-dMonoImageResolution={jpeg_maxdpi}",
        ]

    # PDF/A requires embedded fonts, so Ghostscript substitutes any font the
    # input does not embed. -dNONATIVEFONTMAP makes it choose from its own URW
    # fonts instead of the platform's (fontconfig, or macOS/Windows system
    # fonts), so the output does not depend on what fonts happen to be
    # installed; on macOS the native map embedded tens of megabytes of system
    # fonts (#1369). Fonts that are embedded in the input are unaffected.
    # Subsetting fonts can damage the encoding of fonts embedded in the input
    # (#1592), so the caller may only enable it when there are none.
    font_args = ['-dNONATIVEFONTMAP']
    if not subset_fonts:
        font_args.append('-dSubsetFonts=false')

    # nb no need to specify ProcessColorModel when ColorConversionStrategy
    # is set; see:
    # https://bugs.ghostscript.com/show_bug.cgi?id=699392
    args_gs = (
        [
            GS,
            "-dBATCH",
            "-dNOPAUSE",
            "-dSAFER",
            f"-dCompatibilityLevel={str(pdf_version)}",
            "-sDEVICE=pdfwrite",
            "-dAutoRotatePages=/None",
            f"-sColorConversionStrategy={color_conversion_strategy}",
        ]
        + (['-dPDFSTOPONERROR'] if stop_on_error else [])
        + compression_args
        + downsample_args
        + font_args
        + [
            f"-dJPEGQ={effective_jpeg_quality}",  # See note above on JPEG quality
            f"-dPDFA={pdfa_part}",
            "-dPDFACompatibilityPolicy=1",
            "-o",
            fspath(output_file),
            "-sstdout=%stderr",  # Literal %s, not string interpolation
        ]
    )
    args_gs.extend(fspath(s) for s in pdf_pages)  # Stringify Path objs
    try:
        with GhostscriptFollower(progressbar_class) as pbar:
            p = run_polling_stderr(
                args_gs,
                stderr=PIPE,
                check=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                callback=pbar,
            )
    except CalledProcessError as e:
        # Ghostscript does not change return code when it fails to create
        # PDF/A - check PDF/A status elsewhere
        log.error(e.stderr)
        raise SubprocessOutputError('Ghostscript PDF/A rendering failed') from e
    else:
        stderr = p.stderr
        # If there is an error we log the whole stderr, except for filtering
        # duplicates.
        if _gs_error_reported(stderr):
            # Ghostscript outputs the pattern **** Error: ....  frequently.
            # Occasionally the error message is spammed many times. We filter
            # out duplicates of this message using the filter above. We use
            # the **** pattern to split the stderr into parts.
            for part in stderr.split('****'):
                log.error(part)
        if _gs_devicen_reported(stderr):
            # Ghostscript could not normalize the DeviceN colorspace for PDF/A,
            # even if the user requested a conversion strategy. The output is
            # liable to render blank in some viewers, so raise regardless of the
            # strategy and tailor the guidance to what was attempted.
            raise ColorConversionNeededError(color_conversion_strategy)
        _warn_style_lost_substitutions(stderr)
