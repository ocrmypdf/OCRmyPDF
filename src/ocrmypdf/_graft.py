# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 Danny Ward
# SPDX-License-Identifier: MPL-2.0

"""For grafting text-only PDF pages onto freeform PDF pages."""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from ocrmypdf.hocrtransform import OcrElement

from pikepdf import (
    Array,
    ContentStreamInlineImage,
    ContentStreamInstruction,
    Dictionary,
    Integer,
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

from ocrmypdf._annots import (
    link_annotations,
    link_destinations,
    transfer_link_annotations,
)
from ocrmypdf._jobcontext import PdfContext
from ocrmypdf._options import ProcessingMode
from ocrmypdf._pipeline import VECTOR_PAGE_DPI


class RenderMode(Enum):
    """Controls where the OCR text layer is placed relative to page content.

    ON_TOP: Text layer renders above page content (reserved for future use).
    UNDERNEATH: Text layer renders below page content (current default behavior).
    """

    ON_TOP = 0
    UNDERNEATH = 1


@dataclass(frozen=True, slots=True)
class Fpdf2PageInfo:
    """Information needed to render and graft an fpdf2 page."""

    pageno: int
    hocr_path: Path
    dpi: float
    autorotate_correction: int
    emplaced_page: bool


@dataclass(frozen=True, slots=True)
class Fpdf2ParsedPage:
    """Parsed page data ready for fpdf2 rendering."""

    pageno: int
    ocr_tree: OcrElement
    dpi: float
    autorotate_correction: int
    emplaced_page: bool


# Alias for backward compatibility with plan documentation
Fpdf2DirectPage = Fpdf2ParsedPage


def _compute_text_misalignment(
    content_rotation: int, autorotate_correction: int, emplaced_page: bool
) -> int:
    """Compute rotation needed to align text layer with page content.

    Args:
        content_rotation: Original page /Rotate value (degrees).
        autorotate_correction: Rotation applied during rasterization (degrees).
        emplaced_page: Whether the page content was replaced with rasterized image.

    Returns:
        Rotation in degrees to apply to text layer to align with content.
    """
    if emplaced_page:
        # New image is upright after autorotation was applied
        content_rotation = autorotate_correction
    text_rotation = autorotate_correction
    return (text_rotation - content_rotation) % 360


def _compute_page_rotation(
    content_rotation: int, autorotate_correction: int, emplaced_page: bool
) -> int:
    """Compute final page /Rotate value after grafting.

    Args:
        content_rotation: Original page /Rotate value (degrees).
        autorotate_correction: Rotation applied during rasterization (degrees).
        emplaced_page: Whether the page content was replaced with rasterized image.

    Returns:
        Final /Rotate value for the page.
    """
    if emplaced_page:
        content_rotation = autorotate_correction
    return (content_rotation - autorotate_correction) % 360


def _build_text_layer_ctm(
    text_width: float,
    text_height: float,
    page_width: float,
    page_height: float,
    page_origin_x: float,
    page_origin_y: float,
    text_rotation: int,
):
    """Build transformation matrix to align text layer with page content.

    Always computes the full CTM to handle non-zero page origins (e.g.,
    JSTOR PDFs with MediaBox like [0, 100, 595, 982]) and minor scale
    differences due to DPI rounding.

    Args:
        text_width: Width of text layer mediabox.
        text_height: Height of text layer mediabox.
        page_width: Width of target page mediabox.
        page_height: Height of target page mediabox.
        page_origin_x: X origin of target page mediabox.
        page_origin_y: Y origin of target page mediabox.
        text_rotation: Rotation in degrees (clockwise) to apply to text layer.

    Returns:
        pikepdf.Matrix transformation matrix, or None if identity.
    """
    from pikepdf import Matrix

    wt, ht = text_width, text_height

    # Center text, rotate, scale to fit page, then position at page origin
    translate = Matrix().translated(-wt / 2, -ht / 2)
    untranslate = Matrix().translated(page_width / 2, page_height / 2)
    corner = Matrix().translated(page_origin_x, page_origin_y)

    # Negate rotation because input is clockwise angle
    rotate = Matrix().rotated(-text_rotation % 360)

    # Swap dimensions if 90 or 270 degree rotation
    if text_rotation in (90, 270):
        wt, ht = ht, wt

    # Scale to fit page dimensions
    scale_x = page_width / wt if wt else 1.0
    scale_y = page_height / ht if ht else 1.0
    scale = Matrix().scaled(scale_x, scale_y)

    ctm = translate @ rotate @ scale @ untranslate @ corner

    # Return None if the result is effectively identity
    identity = Matrix()
    if ctm == identity:
        return None

    return ctm


log = logging.getLogger(__name__)
MAX_REPLACE_PAGES = 100

#: Acrobat's private, and after any rewrite stale, text search index.
PIECEINFO_SEARCHINDEX = NamePath.PieceInfo.SearchIndex

#: A page's font resources.
RESOURCES_FONT = NamePath.Resources.Font

#: A page's graphics state resources.
RESOURCES_EXTGSTATE = NamePath.Resources.ExtGState


def _ensure_dictionary(obj: Dictionary | Stream, name: Name):
    if name not in obj:
        obj[name] = Dictionary({})
    return obj[name]


_OP_BT = Operator('BT')
_OP_ET = Operator('ET')
_OP_TJ_STRING = Operator('Tj')
_OP_TJ_ARRAY = Operator('TJ')
_OP_QUOTE = Operator("'")
_OP_DOUBLE_QUOTE = Operator('"')
_OP_TD = Operator('Td')
_OP_TD_LEADING = Operator('TD')
_OP_TM = Operator('Tm')
_OP_T_STAR = Operator('T*')
_OP_TL = Operator('TL')
_OP_TW = Operator('Tw')
_OP_TC = Operator('Tc')

# Operators that paint text. A single BT/ET block can change Tr between text
# runs, so visibility must be checked for each text-showing operator.
_TEXT_SHOWING_OPERATORS = frozenset(
    (_OP_TJ_STRING, _OP_TJ_ARRAY, _OP_QUOTE, _OP_DOUBLE_QUOTE)
)

# Operators that actually mark the page. Everything else only manipulates the
# graphics or text state, so a content stream containing none of these draws
# nothing. 'INLINE IMAGE' is pikepdf's pseudo-operator for a BI...ID...EI block.
_PAINTING_OPERATORS = _TEXT_SHOWING_OPERATORS | frozenset(
    Operator(op)
    for op in (
        'S',
        's',
        'f',
        'F',
        'f*',
        'B',
        'B*',
        'b',
        'b*',
        'sh',
        'Do',
        'EI',
        'INLINE IMAGE',
    )
)

# Operators that move to a new line of text. They position it from the text line
# matrix, which text-showing operators do not change (ISO 32000-2, 9.4.2 and
# 9.4.3), so where later text goes does not depend on any text shown before
# them. The quote operators move to a new line before showing their string.
_NEW_LINE_OPERATORS = frozenset(
    (_OP_TD, _OP_TD_LEADING, _OP_TM, _OP_T_STAR, _OP_QUOTE, _OP_DOUBLE_QUOTE)
)

# Operators that only position text, whose effect ends with the text object.
_TEXT_OBJECT_ONLY_OPERATORS = frozenset((_OP_BT, _OP_ET, _OP_TD, _OP_TM, _OP_T_STAR))

# Operators that each set one graphics state parameter outright, replacing
# what the last use of the same operator set: the text state operators, which
# outlive the text object since text state is part of the graphics state
# (ISO 32000-2, 9.3.1), and the device-independent graphics state operators.
# Of a run of state operators, only the last use of each of these matters. gs
# is not one: each use sets only the parameters its dictionary lists.
_REPLACING_STATE_OPERATORS = frozenset(
    Operator(op)
    for op in (
        *('Tc', 'Tw', 'Tz', 'TL', 'Tf', 'Tr', 'Ts'),
        *('w', 'J', 'j', 'M', 'd', 'ri', 'i'),
    )
)

# Colour operators, for stroking and nonstroking colour. These are not
# independent: SC, SCN, sc and scn set a colour in the colour space that the
# others set, so one cannot be moved past another of the same kind.
_STROKING_COLOUR_OPERATORS = frozenset(
    Operator(op) for op in ('CS', 'SC', 'SCN', 'G', 'RG', 'K')
)
_NONSTROKING_COLOUR_OPERATORS = frozenset(
    Operator(op) for op in ('cs', 'sc', 'scn', 'g', 'rg', 'k')
)

# State operators that nothing in a run of them reads.
_STATE_RUN_OPERATORS = (
    _REPLACING_STATE_OPERATORS
    | _STROKING_COLOUR_OPERATORS
    | _NONSTROKING_COLOUR_OPERATORS
)

_ContentOperation = tuple[Collection[Object], Operator]
_TextObjectOperation = tuple[Collection[Object], Operator, int]


@dataclass(frozen=True, slots=True)
class _StrippedContent:
    """A content stream rebuilt without its invisible text."""

    content: bytes
    vestigial: bool
    """True if the content stream paints nothing at all."""


def _strip_invisible_text_from_form_xobjects(
    pdf: Pdf,
    resources: Object,
    name: Name,
    visited: dict[tuple[int, int], bool],
) -> bool:
    """Recurse into the Form XObject drawn by ``name Do`` and strip it too.

    Returns True if the form paints nothing once stripped, meaning the caller
    should stop drawing it.

    Text in the form that is shown before the form sets its own rendering
    mode inherits the mode of whatever draws the form. The same form can be
    drawn by other pages, or elsewhere on this page, in another mode, and
    stripping rewrites the one stream they all share. So only text that the
    form itself makes invisible is stripped; text in the inherited mode is
    kept, since it may be visible where the form is drawn again.
    """
    # None covers a dangling name and a non-dictionary /XObject alike; there is
    # nothing we can strip in either case.
    xobj = resources.get(NamePath(Name.XObject, name))
    # A Form XObject is always a stream, and image XObjects carry no text
    # operators, so anything else here is nothing we can strip.
    if not isinstance(xobj, Stream) or xobj.get(Name.Subtype) != Name.Form:
        return False
    key = (xobj.objgen[0], xobj.objgen[1])
    if key == (0, 0):
        return False  # a direct object we cannot identify
    if key in visited:
        return visited[key]
    # A Form XObject may reference itself transitively, so never revisit one.
    # Mark it as painting while in progress, so a recursive Do is kept.
    visited[key] = False
    stripped = _strip_invisible_text_from_content(
        pdf,
        xobj,
        xobj.get(Name.Resources, Dictionary()),
        visited,
        initial_render_mode=_UNKNOWN_RENDER_MODE,
    )
    xobj.write(stripped.content)
    visited[key] = stripped.vestigial
    return stripped.vestigial


_OP_TR = Operator('Tr')

# The rendering mode after a malformed Tr. It is not 3, so text shown in it is
# kept.
_UNKNOWN_RENDER_MODE = -1


def _tr_mode(operands: Collection[object]) -> int:
    """Return the mode that a Tr sets, or _UNKNOWN_RENDER_MODE.

    Viewers disagree about a Tr whose operand is missing, not an integer or
    out of range, and about one with extra operands: some ignore it, some use
    mode 0, some use the last operand. A real number is not an integer even
    when it is whole, such as 3.0, which Poppler ignores. Text shown after
    such a Tr may be visible in some viewer, so its mode is unknown.
    """
    if len(operands) != 1:
        return _UNKNOWN_RENDER_MODE
    (operand,) = operands
    # A plain int under pikepdf's default (implicit) conversion mode, or a
    # pikepdf.Integer under explicit conversion mode
    if isinstance(operand, bool) or not isinstance(operand, (int, Integer)):
        return _UNKNOWN_RENDER_MODE
    mode = int(operand)
    return mode if 0 <= mode <= 7 else _UNKNOWN_RENDER_MODE


def _negated_number(operand: object) -> Decimal | None:
    """Return the negative of a numeric operand exactly, or None if not a number."""
    try:
        float(operand)  # type: ignore[arg-type]
        return Decimal(0) - Decimal(str(operand))
    except (TypeError, ValueError, InvalidOperation):
        return None


_RENDER_MODE_INVISIBLE = 3
_RENDER_MODE_CLIP = 7


def _unused_clip_text_objects(
    instructions: Sequence[ContentStreamInstruction | ContentStreamInlineImage],
    initial_render_mode: int,
) -> set[int]:
    """Find the text objects whose mode 7 text clips nothing that is painted.

    Text shown in mode 7 paints nothing itself. At ET its glyphs become the
    clipping path until a Q restores the previous one, and a text object that
    shows no glyphs does not clip (ISO 32000-2, 9.3.6). So if nothing is painted
    while that clip is in effect, as for an OCR text layer, the text can be
    removed without changing the page. Text clipping later painting, as for
    image-filled lettering, is visible through what is painted and must stay.

    Returns:
        The index in ``instructions`` of the BT of each text object that shows
        mode 7 text whose clip is unused.
    """
    unused: set[int] = set()
    # One list per graphics state level, of the text objects whose clip is in
    # effect at that level and has not yet been painted through
    pending: list[list[int]] = [[]]
    render_mode = initial_render_mode
    render_mode_stack: list[int] = []
    begin: int | None = None
    clips = False

    for index, instruction in enumerate(instructions):
        operands, operator = instruction.operands, instruction.operator
        if operator == _OP_TR:
            render_mode = _tr_mode(operands)
        elif operator == Operator('q'):
            pending.append([])
            render_mode_stack.append(render_mode)
        elif operator == Operator('Q'):
            # A Q without a matching q restores nothing, so the clip stays
            if len(pending) > 1:
                unused.update(pending.pop())
                render_mode = render_mode_stack.pop()
        elif operator == _OP_BT:
            begin, clips = index, False
        elif operator == _OP_ET:
            if begin is not None and clips:
                pending[-1].append(begin)
            begin = None
        elif operator in _TEXT_SHOWING_OPERATORS and render_mode in (
            _RENDER_MODE_INVISIBLE,
            _RENDER_MODE_CLIP,
        ):
            clips = clips or render_mode == _RENDER_MODE_CLIP
        elif operator in _PAINTING_OPERATORS:
            # Painting shows through every clip in effect, at any level
            for level in pending:
                level.clear()

    # The end of the stream ends the page or form, and the clip with it
    if begin is not None and clips:
        unused.add(begin)
    for level in pending:
        unused.update(level)
    return unused


def _strip_text_object(
    text_object: list[_TextObjectOperation],
    strip_clip_text: bool = False,
) -> tuple[list[_ContentOperation], bool]:
    """Strip the invisible text from one BT ... ET text object.

    Args:
        text_object: The text object's operations, from BT to ET, each with
            the text rendering mode in effect for it.
        strip_clip_text: Whether text shown in mode 7 is invisible too, because
            nothing is painted through the clip it sets.

    Returns:
        The operations to keep, and whether they still form a text object. When
        no text is left to show, only the operations whose effect outlives the
        text object are kept, without BT and ET.
    """
    invisible_modes = (
        {_RENDER_MODE_INVISIBLE, _RENDER_MODE_CLIP}
        if strip_clip_text
        else {_RENDER_MODE_INVISIBLE}
    )
    if all(mode not in invisible_modes for _, _, mode in text_object):
        return [(operands, operator) for operands, operator, _ in text_object], True

    # Invisible text paints nothing, but showing it advances the text position,
    # so removing it would move any visible text that follows on the same line.
    # Walking backwards, note whether visible text follows before the next new
    # line.
    removable = [False] * len(text_object)
    visible_follows = False
    for index in range(len(text_object) - 1, -1, -1):
        operands, operator, mode = text_object[index]
        if operator in _TEXT_SHOWING_OPERATORS:
            if mode in invisible_modes:
                well_formed = (
                    (operator == _OP_QUOTE and len(operands) == 1)
                    or (operator == _OP_DOUBLE_QUOTE and len(operands) == 3)
                    or operator in (_OP_TJ_STRING, _OP_TJ_ARRAY)
                )
                removable[index] = well_formed and not visible_follows
            else:
                visible_follows = True
        if operator in _NEW_LINE_OPERATORS:
            visible_follows = False

    kept: list[_ContentOperation] = []
    for (operands, operator, _mode), remove in zip(text_object, removable, strict=True):
        if not remove:
            kept.append((operands, operator))
        elif operator == _OP_QUOTE:
            # string ' is T* then string Tj
            kept.append(([], _OP_T_STAR))
        elif operator == _OP_DOUBLE_QUOTE:
            # aw ac string " also sets the word and character spacing
            aw, ac, _string = operands
            kept.extend((([aw], _OP_TW), ([ac], _OP_TC), ([], _OP_T_STAR)))

    if any(operator in _TEXT_SHOWING_OPERATORS for _, operator in kept):
        return kept, True

    # Nothing is left to show. The text matrices end with the text object, but
    # the rest of the text state and the graphics state outlive it, and later
    # text may rely on them, so keep those operations. They are all allowed
    # outside a text object.
    outlives: list[_ContentOperation] = []
    for operands, operator in kept:
        if operator == _OP_TD_LEADING:
            # tx ty TD is -ty TL then tx ty Td. A TD that is not two numbers
            # sets no leading we can know.
            if len(operands) == 2:
                _tx, ty = operands
                leading = _negated_number(ty)
                if leading is not None:
                    # unparse_content_stream accepts plain numbers as operands
                    outlives.append(([cast('Object', leading)], _OP_TL))
        elif operator not in _TEXT_OBJECT_ONLY_OPERATORS:
            outlives.append((operands, operator))
    return outlives, False


def _append_state(stream: list[_ContentOperation], op: _ContentOperation):
    """Append an operation left by an invisible text object.

    The state that consecutive invisible text objects leave behind would
    otherwise accumulate, one set of operators per object. Nothing reads the
    state set within a run of state operators until the run ends, so an
    earlier use in the run of an operator that sets its parameter outright is
    redundant, and so is a colour operator that repeats the last one of its
    kind.
    """
    operands, operator = op
    if operator == _OP_TR and _tr_mode(operands) == _UNKNOWN_RENDER_MODE:
        # Viewers disagree on what a malformed Tr does, so it does not make
        # an earlier Tr redundant.
        stream.append(op)
        return
    if operator in _STATE_RUN_OPERATORS:
        if operator in _STROKING_COLOUR_OPERATORS:
            same_kind = _STROKING_COLOUR_OPERATORS
        elif operator in _NONSTROKING_COLOUR_OPERATORS:
            same_kind = _NONSTROKING_COLOUR_OPERATORS
        else:
            same_kind = frozenset((operator,))
        index = len(stream) - 1
        while index >= 0 and stream[index][1] in _STATE_RUN_OPERATORS:
            earlier_operands, earlier_operator = stream[index]
            if earlier_operator in same_kind:
                if operator in _REPLACING_STATE_OPERATORS:
                    del stream[index]
                elif earlier_operator == operator and list(earlier_operands) == list(
                    operands
                ):
                    return
                else:
                    break
            index -= 1
    stream.append(op)


def _extend_with_text_object(
    stream: list[_ContentOperation],
    text_object: list[_TextObjectOperation],
    strip_clip_text: bool = False,
):
    """Append a text object to ``stream`` without its invisible text."""
    kept, is_text_object = _strip_text_object(text_object, strip_clip_text)
    if is_text_object:
        stream.extend(kept)
    else:
        for op in kept:
            _append_state(stream, op)


def _strip_invisible_text_from_content(
    pdf: Pdf,
    obj: Page | Stream,
    resources: Object,
    visited: dict[tuple[int, int], bool],
    initial_render_mode: int = 0,
) -> _StrippedContent:
    """Strip invisible text from ``obj``'s content stream.

    That is text in mode 3, and text in mode 7 whose clip nothing is painted
    through. ``initial_render_mode`` is ``_UNKNOWN_RENDER_MODE`` when the mode is
    inherited, and text shown in an unknown mode is kept.
    """
    stream: list[_ContentOperation] = []
    in_text_obj = False
    render_mode = initial_render_mode
    render_mode_stack: list[int] = []
    text_objects: list[_TextObjectOperation] = []
    vestigial_names: list[Name] = []
    instructions = parse_content_stream(obj, '')
    unused_clips = _unused_clip_text_objects(instructions, initial_render_mode)
    strip_clip_text = False

    for index, instruction in enumerate(instructions):
        operands, operator = instruction.operands, instruction.operator
        if operator == Operator('Tr'):
            # A malformed Tr leaves the mode unknown, and text shown in an
            # unknown mode is kept
            render_mode = _tr_mode(operands)

        if operator == Operator('q'):
            render_mode_stack.append(render_mode)

        if operator == Operator('Q'):
            # IndexError is raised if stack is empty; try to carry on
            with suppress(IndexError):
                render_mode = render_mode_stack.pop()

        # OCRmyPDF grafts its own text layer as a Form XObject, so the invisible
        # text is not in the page content stream at all. Its text sets render
        # mode 3 itself. A form that paints nothing once stripped is no longer
        # drawn.
        xobject_name = operands[0] if operands else None
        if (
            operator == Operator('Do')
            and not in_text_obj
            and isinstance(xobject_name, Name)
            and _strip_invisible_text_from_form_xobjects(
                pdf, resources, xobject_name, visited
            )
        ):
            vestigial_names.append(xobject_name)
            continue

        if not in_text_obj:
            if operator == _OP_BT:
                in_text_obj = True
                strip_clip_text = index in unused_clips
                text_objects.append((operands, operator, render_mode))
            else:
                stream.append((operands, operator))
        else:
            text_objects.append((operands, operator, render_mode))
            if operator == _OP_ET:
                in_text_obj = False
                _extend_with_text_object(stream, text_objects, strip_clip_text)
                text_objects.clear()

    # A text object left open at the end of the stream is stripped the same way,
    # and left open if any text remains in it.
    if text_objects:
        _extend_with_text_object(stream, text_objects, strip_clip_text)

    for name in vestigial_names:
        # The form is no longer drawn, so unlink it; it drops out at save time.
        # __delitem__ has no NamePath overload, so this step stays a subscript.
        with suppress(KeyError, TypeError):
            del resources[Name.XObject][name]

    vestigial = not any(operator in _PAINTING_OPERATORS for _, operator in stream)

    return _StrippedContent(
        content=unparse_content_stream(stream),
        vestigial=vestigial,
    )


def strip_invisible_text(pdf: Pdf, page: Page):
    # get_resources resolves resources inherited from the page tree
    resources = page.get_resources()
    stripped = _strip_invisible_text_from_content(
        pdf, page, Dictionary() if resources is None else resources, {}
    )
    page.Contents = Stream(pdf, stripped.content)


def discard_text_search_index(pdf: Pdf) -> bool:
    """Discard an embedded Adobe full-text search index from the catalog.

    Adobe Acrobat can embed a full-text search index in the document catalog at
    ``/Root/PieceInfo/SearchIndex``. It is built from the page text, and only
    Acrobat reads it; other viewers ignore it and search the text on the fly.
    Any change to the PDF invalidates the index, so once OCRmyPDF rewrites the
    document (editing the text layer, rasterizing, optimizing) a retained index
    would be stale and return incorrect search results in Acrobat. We cannot
    update this vendor-private data, so we discard it; modern viewers rebuild a
    search index on demand. Returns True if the catalog was modified.
    """
    # A NamePath lookup answers None for a missing /PieceInfo, a non-dictionary
    # one, or a missing /SearchIndex alike, so no exception guard is needed to
    # tolerate a malformed catalog here.
    if pdf.Root.get(PIECEINFO_SEARCHINDEX) is None:
        return False
    pieceinfo = pdf.Root[Name.PieceInfo]
    del pieceinfo[Name.SearchIndex]
    log.debug(
        "Discarded embedded text search index "
        "(/Root/PieceInfo/SearchIndex) because the PDF was rewritten; "
        "it would otherwise be stale."
    )
    # Drop an empty PieceInfo rather than leave a husk behind.
    if len(pieceinfo) == 0:
        del pdf.Root.PieceInfo
    return True


def discard_page_thumbnails(pdf: Pdf) -> int:
    """Discard embedded per-page thumbnail images.

    A page object may carry an optional ``/Thumb`` image XObject — a miniature
    rendering of the page (ISO 32000-2, 12.3.4). It is only a navigation aid and
    modern viewers generate page thumbnails on demand. OCRmyPDF alters page
    appearance (deskew, clean, rasterize, re-render) and plugins may edit pages
    arbitrarily, so any retained thumbnail would be stale and misrepresent its
    page. We discard them; viewers rebuild thumbnails as needed. Returns the
    number of thumbnails removed.
    """
    removed = 0
    for page in pdf.pages:
        pageobj = page.obj
        if Name.Thumb in pageobj:
            del pageobj[Name.Thumb]
            removed += 1
    if removed:
        log.debug(
            "Discarded %d embedded page thumbnail(s) (/Thumb) because the PDF "
            "was rewritten; they would otherwise be stale.",
            removed,
        )
    return removed


def discard_structure_tree(pdf: Pdf) -> bool:
    """Discard the logical structure (tagged-PDF) tree from the document.

    The structure tree (``/Root/StructTreeRoot``, ``/Root/MarkInfo``) maps
    marked content in the page content streams to semantic elements via MCIDs.
    When OCRmyPDF rasterizes pages (force) or strips and rewrites the text layer
    (redo), those MCIDs are destroyed or renumbered, leaving the tree dangling
    and inconsistent with the new content. We cannot rebuild it to match, so we
    discard it; the page-level ``/StructParents`` keys and the annotations'
    ``/StructParent`` keys go too. Returns True if
    the catalog was modified.
    """
    modified = False
    try:
        if Name.StructTreeRoot in pdf.Root:
            del pdf.Root.StructTreeRoot
            modified = True
        if Name.MarkInfo in pdf.Root:
            del pdf.Root.MarkInfo
            modified = True
        for page in pdf.pages:
            if Name.StructParents in page.obj:
                del page.obj[Name.StructParents]
                modified = True
            for annot in page.obj.get_list(Name.Annots, []):
                if isinstance(annot, Dictionary) and Name.StructParent in annot:
                    del annot[Name.StructParent]
                    modified = True
    except (KeyError, TypeError, AttributeError):
        return modified
    if modified:
        log.debug(
            "Discarded the logical structure tree (/Root/StructTreeRoot) "
            "because the PDF was re-OCR'd; it would otherwise be stale."
        )
    return modified


class OcrGrafter:
    """Manages grafting text-only PDFs onto regular PDFs."""

    def __init__(self, context: PdfContext):
        self.context = context
        self.path_base = context.origin

        self.pdf_base = Pdf.open(self.path_base, conversion_mode='explicit')

        self.pdfinfo = context.pdfinfo
        self.output_file = context.get_path('graft_layers.pdf')

        self._link_targets: dict[tuple[int, int], list[Array]] | None = None
        self.emplacements = 1
        self.render_mode = RenderMode.UNDERNEATH

        # Check renderer type
        pdf_renderer = context.options.pdf_renderer
        self.use_sandwich_renderer = pdf_renderer == 'sandwich'

        # For fpdf2: accumulate pages before rendering
        self.fpdf2_hocr_pages: list[Fpdf2PageInfo] = []
        self.fpdf2_parsed_pages: list[Fpdf2ParsedPage] = []

    def graft_page(
        self,
        *,
        pageno: int,
        image: Path | None,
        ocr_output: Path | None,
        ocr_tree: OcrElement | None,
        autorotate_correction: int,
    ):
        """Graft OCR output onto a page of the base PDF.

        Args:
            pageno: Zero-based page number.
            image: Path to the visible page image PDF, or None if not replacing.
            ocr_output: Path to OCR output file. For fpdf2 renderer this is an
                hOCR file; for sandwich renderer this is a text-only PDF.
            ocr_tree: OCR tree for fpdf2 renderer.
            autorotate_correction: Orientation correction in degrees (0, 90, 180, 270).
        """
        if self.context.options.mode == ProcessingMode.strip_text:
            # Strip mode: remove the invisible OCR text layer in place without
            # rasterizing or grafting anything. Honor --pages if specified.
            options = self.context.options
            if not options.pages or pageno in options.pages:
                strip_invisible_text(self.pdf_base, self.pdf_base.pages[pageno])
            return

        if ocr_output and ocr_tree:
            raise ValueError(
                'Cannot specify both ocr_output and ocr_tree for fpdf2 renderer'
            )
        # Handle image emplacement first
        emplaced_page = False
        content_rotation = self.pdfinfo[pageno].rotation
        path_image = Path(image).resolve() if image else None
        if path_image is not None and path_image != self.path_base:
            # We are updating the old page with a rasterized PDF of the new
            # page (without changing objgen, to preserve references)
            log.debug("Emplacement update")
            base_page = self.pdf_base.pages[pageno]
            links = []
            destinations = []
            if self.context.options.mode != ProcessingMode.force_ocr_no_links:
                if self._link_targets is None:
                    self._link_targets = link_destinations(self.pdf_base)
                destinations = self._link_targets.get(base_page.obj.objgen, [])
                links = link_annotations(base_page)
            old_mediabox = cast(
                tuple[float, float, float, float],
                tuple(float(v) for v in base_page.mediabox),
            )
            with Pdf.open(path_image, conversion_mode='explicit') as pdf_image:
                self.emplacements += 1
                foreign_image_page = pdf_image.pages[0]
                self.pdf_base.pages.append(foreign_image_page)
                local_image_page = self.pdf_base.pages[-1]
                self.pdf_base.pages[pageno].emplace(
                    local_image_page, retain=(Name.Parent,)
                )
                del self.pdf_base.pages[-1]
            emplaced_page = True
            if links or destinations:
                # The image page shows the old page as displayed, then turned
                # by the orientation correction.
                transfer_link_annotations(
                    links,
                    self.pdf_base.pages[pageno],
                    destinations=destinations,
                    old_mediabox=old_mediabox,
                    rotation=(content_rotation - autorotate_correction) % 360,
                )

        # Apply the orientation correction whether or not a text layer is
        # grafted, since OCR may have timed out or been skipped after
        # orientation detection. Text layers are aligned by their own
        # transform and do not depend on the page's /Rotate.
        page_rotation = _compute_page_rotation(
            content_rotation, autorotate_correction, emplaced_page
        )
        if emplaced_page or page_rotation != content_rotation:
            self.pdf_base.pages[pageno].Rotate = page_rotation

        if self.use_sandwich_renderer:
            # Sandwich renderer: graft pre-rendered PDF immediately
            if ocr_output:
                text_misaligned = _compute_text_misalignment(
                    content_rotation, autorotate_correction, emplaced_page
                )
                self._graft_sandwich_text_layer(
                    pageno=pageno,
                    textpdf=ocr_output,
                    text_rotation=text_misaligned,
                )
        else:
            # fpdf2 renderer: accumulate page info for batch rendering.
            # The hOCR coordinates are in the corrected (upright) coordinate system.
            # We store autorotate_correction and emplaced_page to align the text
            # layer when grafting.
            if ocr_tree:
                self.fpdf2_parsed_pages.append(
                    Fpdf2ParsedPage(
                        ocr_tree=ocr_tree,
                        pageno=pageno,
                        autorotate_correction=autorotate_correction,
                        emplaced_page=emplaced_page,
                        # Vector-only pages have no image DPI in pdfinfo, so
                        # prefer the DPI the OCR engine saw, as for hOCR below.
                        dpi=ocr_tree.dpi
                        or self.pdfinfo[pageno].dpi.to_scalar()
                        or float(VECTOR_PAGE_DPI),
                    )
                )
            if ocr_output:
                self.fpdf2_hocr_pages.append(
                    Fpdf2PageInfo(
                        hocr_path=ocr_output,
                        pageno=pageno,
                        autorotate_correction=autorotate_correction,
                        emplaced_page=emplaced_page,
                        dpi=self.pdfinfo[pageno].dpi.to_scalar(),
                    )
                )

    def finalize(self):
        # Can have hocr OR parsed pages OR neither (no OCR), but not both
        assert not (self.fpdf2_hocr_pages and self.fpdf2_parsed_pages), (
            "Can't have both hocr and ocrtree pages"
        )

        if self.fpdf2_hocr_pages:
            # Render all pages with fpdf2, then graft
            parsed_pages = self._parse_hocr_pages()
            self.fpdf2_parsed_pages = parsed_pages

        if self.fpdf2_parsed_pages:
            self._render_and_graft_fpdf2_pages()

        discard_text_search_index(self.pdf_base)
        discard_page_thumbnails(self.pdf_base)
        options = self.context.options
        if options.is_force_mode or options.mode == ProcessingMode.redo:
            discard_structure_tree(self.pdf_base)
        self.pdf_base.save(self.output_file)
        self.pdf_base.close()
        return self.output_file

    def _parse_hocr_pages(self) -> list[Fpdf2ParsedPage]:
        """Render all pages to multi-page PDF with shared fonts, then graft."""
        from ocrmypdf.hocrtransform.hocr_parser import HocrParser
        from ocrmypdf.hocrtransform.word_breaks import join_divided_words

        log.debug(
            "Parsing %d pages with HocrParser",
            len(self.fpdf2_hocr_pages),
        )

        # Parse all hOCR files and collect OcrElements
        pages_data: list[Fpdf2ParsedPage] = []
        for page_info in self.fpdf2_hocr_pages:
            if page_info.hocr_path.stat().st_size == 0:
                continue  # Skip empty pages

            # Parse hOCR to OcrElement
            parser = HocrParser(page_info.hocr_path)
            ocr_tree = parser.parse()

            # OCR engines write the page's plain text next to its hOCR
            text_path = page_info.hocr_path.with_suffix('.txt')
            if text_path.exists():
                text = text_path.read_text(encoding='utf-8', errors='replace')
                join_divided_words(ocr_tree, text)

            # Use DPI from hOCR (scan_res) which reflects actual rasterization DPI.
            # Fall back to pdfinfo DPI or VECTOR_PAGE_DPI for vector-only pages.
            effective_dpi = ocr_tree.dpi or page_info.dpi or float(VECTOR_PAGE_DPI)
            pages_data.append(
                Fpdf2ParsedPage(
                    pageno=page_info.pageno,
                    ocr_tree=ocr_tree,
                    dpi=effective_dpi,
                    autorotate_correction=page_info.autorotate_correction,
                    emplaced_page=page_info.emplaced_page,
                )
            )

        return pages_data

    def _render_and_graft_fpdf2_pages(self):
        font_dir = Path(__file__).parent / "data"

        # Render all pages to single PDF
        multi_page_pdf_path = self.context.get_path('fpdf2_multipage.pdf')

        from ocrmypdf.font import MultiFontManager
        from ocrmypdf.fpdf_renderer import Fpdf2MultiPageRenderer

        multi_font_manager = MultiFontManager(font_dir)
        # Build renderer input as (pageno, ocr_tree, dpi) tuples
        renderer_pages_data = [
            (parsed.pageno, parsed.ocr_tree, parsed.dpi)
            for parsed in self.fpdf2_parsed_pages
        ]
        renderer = Fpdf2MultiPageRenderer(
            pages_data=renderer_pages_data,
            multi_font_manager=multi_font_manager,
            invisible_text=True,
        )

        renderer.render(multi_page_pdf_path)

        # Now graft each page from the multi-page PDF
        with Pdf.open(multi_page_pdf_path, conversion_mode='explicit') as pdf_text:
            for idx, parsed in enumerate(self.fpdf2_parsed_pages):
                # Copy page from multi-page PDF
                text_page = pdf_text.pages[idx]

                content_rotation = self.pdfinfo[parsed.pageno].rotation
                text_misaligned = _compute_text_misalignment(
                    content_rotation,
                    parsed.autorotate_correction,
                    parsed.emplaced_page,
                )
                self._graft_fpdf2_text_layer(parsed.pageno, text_page, text_misaligned)

        # Clean up multi-page PDF if not keeping temp files
        if not self.context.options.keep_temporary_files:
            with suppress(FileNotFoundError):
                multi_page_pdf_path.unlink()

    def _graft_fpdf2_text_layer(self, pageno: int, text_page: Page, text_rotation: int):
        """Graft a single text page onto the base PDF.

        Similar to existing _graft_text_layer but works with
        already-rendered pikepdf Page instead of file path.

        Args:
            pageno: Zero-based page number.
            text_page: The text-only PDF page to graft.
            text_rotation: Rotation to apply to align text with content (degrees).
        """
        from pikepdf import Array

        base_page = self.pdf_base.pages[pageno]

        # Extract content stream from text_page
        text_contents = text_page.Contents.read_bytes()

        # Get the mediabox from the text page
        mediabox = Array([float(x) for x in text_page.mediabox])  # type: ignore[misc]
        wt = float(mediabox[2]) - float(mediabox[0])
        ht = float(mediabox[3]) - float(mediabox[1])

        # Get base page mediabox
        base_mediabox = base_page.mediabox
        wp = float(base_mediabox[2]) - float(base_mediabox[0])
        hp = float(base_mediabox[3]) - float(base_mediabox[1])

        # Create Form XObject from text page content
        base_resources = _ensure_dictionary(base_page.obj, Name.Resources)
        base_xobjs = _ensure_dictionary(base_resources, Name.XObject)
        text_xobj_name = Name.random(prefix="OCR-")
        xobj = self.pdf_base.make_stream(text_contents)
        base_xobjs[text_xobj_name] = xobj
        xobj.Type = Name.XObject
        xobj.Subtype = Name.Form
        xobj.FormType = 1
        # The form's content is in the text page's coordinate space; the CTM
        # below maps it onto the base page
        xobj.BBox = mediabox

        # Copy resources from text page's Resources to xobj
        # We need to handle this carefully since text_page is from a foreign PDF
        if text_page.obj.get_dict(Name.Resources):
            # Create empty Resources dictionary for xobj
            xobj_resources = _ensure_dictionary(xobj, Name.Resources)

            # Copy fonts if they exist
            text_fonts = text_page.obj.get_dict(RESOURCES_FONT)
            if text_fonts:
                xobj_fonts = _ensure_dictionary(xobj_resources, Name.Font)
                # Copy each font from the foreign PDF
                for font_name, font_obj in text_fonts.items():
                    xobj_fonts[font_name] = self.pdf_base.copy_foreign(font_obj)

            # Copy ExtGState (graphics state) if it exists - needed for transparency
            text_extstates = text_page.obj.get_dict(RESOURCES_EXTGSTATE)
            if text_extstates:
                xobj_extstates = _ensure_dictionary(xobj_resources, Name.ExtGState)
                # Copy each graphics state from the foreign PDF
                for gs_name, gs_obj in text_extstates.items():
                    xobj_extstates[gs_name] = self.pdf_base.copy_foreign(gs_obj)

        # Build transformation matrix for rotation and scaling
        ctm = _build_text_layer_ctm(
            wt,
            ht,
            wp,
            hp,
            float(base_mediabox[0]),
            float(base_mediabox[1]),
            text_rotation,
        )
        if ctm is not None:
            pdf_draw_xobj = (
                (b'q %s cm\n' % ctm.encode()) + (b'%s Do\n' % text_xobj_name) + b'Q\n'
            )
        else:
            pdf_draw_xobj = b'q\n' + (b'%s Do\n' % text_xobj_name) + b'\nQ\n'

        new_text_layer = Stream(self.pdf_base, pdf_draw_xobj)

        # Strip old invisible text if redo mode is enabled
        if self.context.options.mode == ProcessingMode.redo:
            strip_invisible_text(self.pdf_base, base_page)

        # Add text layer to base page
        base_page.contents_coalesce()
        base_page.contents_add(
            new_text_layer, prepend=self.render_mode == RenderMode.UNDERNEATH
        )
        base_page.contents_coalesce()

    def _graft_sandwich_text_layer(
        self,
        *,
        pageno: int,
        textpdf: Path,
        text_rotation: int,
    ):
        """Graft a pre-rendered text-only PDF onto the base PDF.

        This is used by the sandwich renderer which generates PDFs directly
        from Tesseract rather than going through hOCR.
        """
        from pikepdf import PdfError

        log.debug("Grafting sandwich text layer")
        if Path(textpdf).stat().st_size == 0:
            return

        try:
            with Pdf.open(textpdf, conversion_mode='explicit') as pdf_text:
                pdf_text_contents = pdf_text.pages[0].Contents.read_bytes()

                base_page = self.pdf_base.pages[pageno]

                # Get font from the text PDF
                font = None
                font_key = None
                for f in ('/f-0-0', '/F1'):
                    pdf_text_font = pdf_text.pages[0].obj.get(RESOURCES_FONT(f))
                    if pdf_text_font is not None:
                        font_key = Name(f)
                        font = self.pdf_base.copy_foreign(pdf_text_font)
                        break

                # Get mediabox dimensions for rotation calculations
                mediabox = pdf_text.pages[0].mediabox
                wt = float(mediabox[2]) - float(mediabox[0])
                ht = float(mediabox[3]) - float(mediabox[1])

                base_mediabox = base_page.mediabox
                wp = float(base_mediabox[2]) - float(base_mediabox[0])
                hp = float(base_mediabox[3]) - float(base_mediabox[1])

                # Build transformation matrix for rotation and scaling
                ctm = _build_text_layer_ctm(
                    wt,
                    ht,
                    wp,
                    hp,
                    float(base_mediabox[0]),
                    float(base_mediabox[1]),
                    text_rotation,
                )
                log.debug("Grafting with ctm %r", ctm)

                # Create Form XObject
                base_resources = _ensure_dictionary(base_page.obj, Name.Resources)
                base_xobjs = _ensure_dictionary(base_resources, Name.XObject)
                text_xobj_name = Name.random(prefix="OCR-")
                xobj = self.pdf_base.make_stream(pdf_text_contents)
                base_xobjs[text_xobj_name] = xobj
                xobj.Type = Name.XObject
                xobj.Subtype = Name.Form
                xobj.FormType = 1
                # The form's content is in the text page's coordinate space;
                # the CTM maps it onto the base page
                xobj.BBox = [float(v) for v in mediabox]

                # Add font to xobj resources
                if font_key is not None and font is not None:
                    xobj_resources = _ensure_dictionary(xobj, Name.Resources)
                    xobj_fonts = _ensure_dictionary(xobj_resources, Name.Font)
                    if font_key not in xobj_fonts:
                        xobj_fonts[font_key] = font

                if ctm is not None:
                    pdf_draw_xobj = (
                        (b'q %s cm\n' % ctm.encode())
                        + (b'%s Do\n' % text_xobj_name)
                        + b'\nQ\n'
                    )
                else:
                    pdf_draw_xobj = b'q\n' + (b'%s Do\n' % text_xobj_name) + b'\nQ\n'
                new_text_layer = Stream(self.pdf_base, pdf_draw_xobj)

                if self.context.options.mode == ProcessingMode.redo:
                    strip_invisible_text(self.pdf_base, base_page)
                base_page.contents_coalesce()
                base_page.contents_add(
                    new_text_layer, prepend=self.render_mode == RenderMode.UNDERNEATH
                )
                base_page.contents_coalesce()

                # Add font to page resources
                if font_key is not None and font is not None:
                    page_resources = _ensure_dictionary(base_page.obj, Name.Resources)
                    page_fonts = _ensure_dictionary(page_resources, Name.Font)
                    if font_key not in page_fonts:
                        page_fonts[font_key] = font
        except (FileNotFoundError, PdfError):
            # PdfError occurs if a 0-length file is written e.g. due to OCR timeout
            pass
