# SPDX-FileCopyrightText: 2026 Naman Chawla
# SPDX-License-Identifier: MPL-2.0

"""Find OCR text that is hidden because the scan is painted over it.

Most OCR software hides its text by setting an invisible text rendering mode. Some,
such as ABBYY FineReader, hocr2pdf, and OCRmyPDF v2.2 and earlier, writes ordinary
text and then paints the scanned page over it. Nobody can see that text either, but
nothing about the text itself says so.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from contextlib import suppress
from typing import NamedTuple

from pikepdf import (
    Array,
    ContentStreamInlineImage,
    ContentStreamInstruction,
    Dictionary,
    Matrix,
    Name,
    NamePath,
    Object,
    Operator,
    Page,
    Pdf,
    Stream,
    parse_content_stream,
    unparse_content_stream,
)

from ocrmypdf._pageboxes import coerce_box
from ocrmypdf.pdfinfo._contentstream import (
    _INVISIBLE_TEXT_RENDER_MODES,
    _text_render_mode,
)

# How much of the page an image may leave uncovered at each edge, in PDF units.
# Scans often miss the page size by a fraction of a unit, and no text can be read
# in a border this narrow.
MAX_UNCOVERED_BORDER = 1.0

_Instruction = ContentStreamInstruction | ContentStreamInlineImage


class _GraphicsState(NamedTuple):
    """The parts of the graphics state that decide what can be seen."""

    ctm: Matrix = Matrix()
    text_render_mode: int = 0
    paints_all: bool = True
    """False while a clipping path, transparency or overprinting is in effect.

    What is below an opaque image may be visible then.
    """


def _resource(
    resources: Dictionary, category: Name, operands: Collection[Object]
) -> Object | None:
    """Look up the resource that an instruction names."""
    name = next(iter(operands), None)
    return resources.get(NamePath(category, name)) if isinstance(name, Name) else None


def _names_inks(colorspace: Object | None) -> bool:
    """Check if a color space names its inks.

    An ink may be absent from the output device or be /None, which paints nothing.
    """
    if not isinstance(colorspace, Array) or len(colorspace) < 2:
        return False
    if colorspace[0] == Name.Indexed:
        return _names_inks(colorspace[1])
    return colorspace[0] in (Name.Separation, Name.DeviceN)


def _is_opaque_image(xobject: Object | None) -> bool:
    return (
        isinstance(xobject, Stream)
        and xobject.get(Name.Subtype) == Name.Image
        and not xobject.get_bool(Name.ImageMask, False, coerce=True)
        and not xobject.get_int(Name.SMaskInData, 0, coerce=True)
        and not any(key in xobject for key in (Name.SMask, Name.Mask, Name.OC))
        and not _names_inks(xobject.get(Name.ColorSpace))
    )


def _is_transparent(state: Object | None) -> bool:
    """Check if a graphics state dictionary may let what is below an image show."""
    if not isinstance(state, Dictionary):
        return False
    # OP also applies to images if there is no op
    overprint = Name.op if Name.op in state else Name.OP
    return (
        state.get_bool(overprint, False, coerce=True)
        or state.get_float(Name.ca, 1.0, coerce=True) != 1.0
        or state.get(Name.SMask, Name('/None')) != Name('/None')
        or state.get(Name.BM, Name.Normal) not in (Name.Normal, Name.Compatible)
    )


def _covers_page(ctm: Matrix, page: Page) -> bool:
    """Check if an image drawn with ``ctm`` covers the whole page.

    The crop box is not enough. Text outside it is not under the image, and can be
    seen if the crop box is changed or ignored.
    """
    try:
        to_image = ctm.inverse()
    except ValueError:
        return False  # drawn without any width or height
    left, bottom, right, top = coerce_box(page.mediabox.as_list())
    # An image is drawn into the unit square
    return all(
        0 <= u <= 1 and 0 <= v <= 1
        for x in (left + MAX_UNCOVERED_BORDER, right - MAX_UNCOVERED_BORDER)
        for y in (bottom + MAX_UNCOVERED_BORDER, top - MAX_UNCOVERED_BORDER)
        for u, v in (to_image.transform((x, y)),)
    )


def _covered_text(
    page: Page, resources: Dictionary, instructions: Iterable[_Instruction]
) -> dict[int, int]:
    """Find the text that an opaque image hides later in the content stream.

    Only an image that covers the whole page counts, so where the text is does
    not matter.

    Returns:
        The text rendering mode of each hidden text-showing instruction, by its
        index in ``instructions``.
    """
    state = _GraphicsState()
    stack: list[_GraphicsState] = []
    # For each marked content sequence we are in, whether viewers can turn it off
    optional: list[bool] = []
    shown: dict[int, int] = {}
    covered: dict[int, int] = {}

    for index, instruction in enumerate(instructions):
        operands = instruction.operands
        match str(instruction.operator):
            case 'q':
                stack.append(state)
            case 'Q' if stack:
                state = stack.pop()
            case 'cm':
                with suppress(TypeError, ValueError):  # malformed
                    state = state._replace(ctm=Matrix(operands) @ state.ctm)
            case 'W' | 'W*':
                state = state._replace(paints_all=False)
            case 'gs' if _is_transparent(
                _resource(resources, Name.ExtGState, operands)
            ):
                state = state._replace(paints_all=False)
            case 'BMC' | 'BDC':
                optional.append(bool(operands) and operands[0] == Name.OC)
            case 'EMC' if optional:
                optional.pop()
            case 'Tr' if (mode := _text_render_mode(operands)) is not None:
                state = state._replace(text_render_mode=mode)
            case 'Tj' | 'TJ' | "'" | '"':
                if state.text_render_mode not in _INVISIBLE_TEXT_RENDER_MODES:
                    shown[index] = state.text_render_mode
                if state.text_render_mode >= 4:  # adds the text to the clipping path
                    state = state._replace(paints_all=False)
            case 'Do' if (
                state.paints_all
                and not any(optional)
                and _is_opaque_image(_resource(resources, Name.XObject, operands))
                and _covers_page(state.ctm, page)
            ):
                covered |= shown
                shown = {}
    return covered


def hide_covered_text(pdf: Pdf, page: Page) -> bool:
    """Set the invisible text rendering mode for text that the scan covers.

    The page looks the same as before, and the text is an invisible text layer
    like any other from then on.

    Returns:
        True if the page has covered text.
    """
    resources = page.get_resources() or Dictionary()
    xobjects = resources.get_dict(Name.XObject)
    if xobjects is None or not any(map(_is_opaque_image, xobjects.values())):
        return False  # do not spend time on parsing the page
    instructions = parse_content_stream(page)
    covered = _covered_text(page, resources, instructions)
    if not covered:
        return False
    set_mode = Operator('Tr')
    content: list[_Instruction] = []
    for index, instruction in enumerate(instructions):
        if index in covered:
            content += [
                ContentStreamInstruction([3], set_mode),
                instruction,
                ContentStreamInstruction([covered[index]], set_mode),
            ]
        else:
            content.append(instruction)
    page.Contents = Stream(pdf, unparse_content_stream(content))
    return True
