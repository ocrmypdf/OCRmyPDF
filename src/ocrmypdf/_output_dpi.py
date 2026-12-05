# SPDX-FileCopyrightText: 2026 Sviatoslav Barbutsa
# SPDX-License-Identifier: MPL-2.0
"""Limit image resolution in the finished PDF without changing page content."""

from __future__ import annotations

import logging
from decimal import Decimal
from io import BytesIO
from math import floor
from zlib import compress

from pikepdf import (
    Dictionary,
    Name,
    ObjectSet,
    Pdf,
    PdfImage,
    PikepdfError,
    Stream,
    parse_content_stream,
)
from PIL import Image
from PIL.JpegImagePlugin import JpegImageFile

from ocrmypdf.pdfinfo._image import ImageInfo, _process_content_streams

log = logging.getLogger(__name__)


def _images_in_unmeasured_scopes(pdf: Pdf) -> set[tuple[int, int]]:
    """Protect images also painted by annotations, patterns, glyphs or soft masks."""
    images: set[tuple[int, int]] = set()
    for scope in pdf.content_scopes(
        kinds=('appearance', 'pattern', 'glyph', 'softmask')
    ):
        pending = [(scope.content, scope.resources)]
        seen = ObjectSet()
        while pending:
            content, resources = pending.pop()
            if resources is None or not seen.add(content):
                continue
            xobjects = resources.get_dict(Name.XObject)
            if not xobjects:
                continue
            try:
                draws = parse_content_stream(content, operators='Do')
                used = [
                    xobjects.get(draw.operands[0])
                    for draw in draws
                    if len(draw.operands) == 1 and isinstance(draw.operands[0], Name)
                ]
            except PikepdfError:
                # With an unreadable appearance, preserve any image it might draw.
                used = list(xobjects.values())
            for obj in used:
                if not isinstance(obj, Stream):
                    continue
                if obj.get(Name.Subtype) == Name.Image:
                    images.add(obj.objgen)
                elif obj.get(Name.Subtype) == Name.Form:
                    child_resources = obj.get(Name.Resources)
                    if child_resources is None and scope.page is not None:
                        child_resources = scope.page.resources
                    if isinstance(child_resources, Dictionary):
                        pending.append((obj, child_resources))
    return images


def _image_sizes(pdf: Pdf, limit: int) -> dict[tuple[int, int], tuple[int, int]]:
    sizes: dict[tuple[int, int], tuple[int, int]] = {}
    has_oversampled_image = False
    for page in pdf.pages:
        page.externalize_inline_images()
        unit = float(page.obj.get_decimal(Name.UserUnit, Decimal(1), coerce=True))
        for image in _process_content_streams(
            pdf=pdf, container=page.obj, shorthand=(unit, 0, 0, unit, 0, 0)
        ):
            if (
                not isinstance(image, ImageInfo)
                or not image.objgen
                or not image.renderable
            ):
                continue
            dpi = image.dpi
            if min(dpi.x, dpi.y) <= 0:
                continue
            width = max(1, floor(image.width * min(1, limit / dpi.x)))
            height = max(1, floor(image.height * min(1, limit / dpi.y)))
            if width < image.width or height < image.height:
                has_oversampled_image = True
            # A shared image needs enough samples for its largest drawing on any page.
            old_width, old_height = sizes.get(image.objgen, (0, 0))
            sizes[image.objgen] = max(width, old_width), max(height, old_height)
    if not has_oversampled_image:
        return {}
    for protected in _images_in_unmeasured_scopes(pdf):
        sizes.pop(protected, None)
    # A mask can also be painted as an ordinary image. Its drawing size does
    # not account for the resolution needed by the image that uses it as a mask.
    for obj in pdf.objects:
        if isinstance(obj, Stream) and obj.get(Name.Subtype) == Name.Image:
            for key in (Name.SMask, Name.Mask):
                mask = obj.get(key)
                if isinstance(mask, Stream):
                    sizes.pop(mask.objgen, None)
    return sizes


def _resize_image(stream: Stream, size: tuple[int, int]) -> bool:
    image = PdfImage(stream)
    bits = image.bits_per_component
    if (
        size == image.size
        or any(key in stream for key in (Name.Mask, Name.SMask, Name.SMaskInData))
        or Name.ColorSpace not in stream
        or Name.BitsPerComponent not in stream
        or bits not in (1, 2, 4, 8)
        or image.colorspace
        not in ('/DeviceGray', '/DeviceRGB', '/DeviceCMYK', '/ICCBased')
    ):
        return False

    # Keep the original color space and /Decode mapping. Applying the mapping here
    # as well would invert the colors a second time on some scanned pages.
    with image.as_pil_image(apply_decode_array=False, apply_mask=False) as source:
        if (
            source.mode not in ('1', 'L', 'P', 'RGB', 'CMYK')
            or source.size != image.size
        ):
            return False
        if image.indexed != (source.mode == 'P'):
            return False
        for name, params in image.filter_decodeparms:
            if name == '/DCTDecode':
                # Pillow writes CMYK JPEGs with Adobe's inverted samples. Only
                # re-encode a JPEG whose color transform we can reproduce.
                default_transform = int(source.mode == 'RGB')
                if (
                    not isinstance(source, JpegImageFile)
                    or (
                        source.mode == 'CMYK'
                        and source.info.get('adobe_transform') != 0
                    )
                    or (
                        params is not None
                        and params.get(Name.ColorTransform, default_transform)
                        != default_transform
                    )
                ):
                    return False
        if bits == 1 and not image.indexed:
            # Pillow always uses nearest-neighbor on a bilevel image, which can
            # drop a thin stroke entirely. Retain its coverage in grayscale.
            with source.convert('L') as gray:
                resized = gray.resize(size, Image.Resampling.LANCZOS)
            bits = 8
        else:
            resized = source.resize(size, Image.Resampling.LANCZOS)
        with resized:
            if isinstance(source, JpegImageFile):
                buffer = BytesIO()
                resized.save(buffer, format='JPEG', qtables=source.quantization)
                stream.write(buffer.getvalue(), filter=Name.DCTDecode)
            else:
                # Pillow expands sub-byte palette and gray samples into bytes.
                # Pack each row to the original PDF bit depth, including its padding.
                raw_mode = resized.mode
                if raw_mode in ('P', 'L') and bits < 8:
                    raw_mode = f'{raw_mode};{bits}'
                stream.write(
                    compress(resized.tobytes('raw', raw_mode)), filter=Name.FlateDecode
                )
    stream.Width, stream.Height = size
    stream.BitsPerComponent = bits
    return True


def downsample_output_images(pdf: Pdf, limit: int) -> bool:
    """Resize supported images in place, preserving their drawing matrices."""
    changed = False
    for objgen, size in _image_sizes(pdf, limit).items():
        try:
            stream = pdf.get_object(objgen)
            if isinstance(stream, Stream) and _resize_image(stream, size):
                changed = True
        except (PikepdfError, OSError, NotImplementedError) as exc:
            log.warning("Could not downsample image %s: %s", objgen, exc)
    return changed
