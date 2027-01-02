# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 fernandogzp
# SPDX-FileCopyrightText: 2026 Himavanth Karpurapu
# SPDX-FileCopyrightText: 2027 Sallar
# SPDX-License-Identifier: MPL-2.0
"""PDF image analysis."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from decimal import Decimal

from pikepdf import (
    Array,
    Dictionary,
    Matrix,
    Name,
    NamePath,
    Object,
    ObjectSet,
    Pdf,
    PdfImage,
    PdfInlineImage,
    Stream,
    UnsupportedImageTypeError,
)

from ocrmypdf.helpers import RESOURCES_XOBJECT, Resolution
from ocrmypdf.pdfinfo._contentstream import (
    ContentsInfo,
    TextMarker,
    VectorMarker,
    VisibleTextMarker,
    XobjectSettings,
    _get_dpi,
    _ink_from_components,
    _interpret_contents,
    _is_unit_square,
)
from ocrmypdf.pdfinfo._types import (
    FRIENDLY_COLORSPACE,
    FRIENDLY_COMP,
    FRIENDLY_ENCODING,
    UNIT_SQUARE,
    Colorspace,
    Encoding,
    Ink,
)

logger = logging.getLogger()


#: Palette base modes, with the color family and the entries for black and white
_PALETTE_MODES = {
    'L': ('gray', (b'\x00', b'\xff')),
    'RGB': ('rgb', (b'\x00\x00\x00', b'\xff\xff\xff')),
    'CMYK': ('cmyk', (b'\x00\x00\x00\xff', b'\x00\x00\x00\x00')),
}


def _palette_ink(pim: PdfImage | PdfInlineImage) -> Ink:
    """Classify the two palette colors of a 1-bit indexed image.

    Black and white count as mono, since a 1-bit raster reproduces them.
    """
    try:
        palette = pim.palette
        if palette is None:
            return Ink.color
        space, black_and_white = _PALETTE_MODES[palette.base_colorspace]
    except (KeyError, NotImplementedError, TypeError, ValueError):
        return Ink.color  # conservative: we cannot prove it is achromatic

    size = len(black_and_white[0])
    inks = set()
    for start in (0, size):
        color = palette.palette[start : start + size]
        if color not in black_and_white:
            inks.add(_ink_from_components(space, [value / 255 for value in color]))
    if Ink.color in inks:
        return Ink.color
    return Ink.gray if inks else Ink.mono


def _single_colorant_ink(pim: PdfImage | PdfInlineImage) -> Ink:
    """Classify the ink of a 1-bit Separation image, or DeviceN with one colorant.

    Only the black ink is known to be black. The color of any other ink depends
    on the tint transform, which we do not evaluate.
    """
    try:
        colorant = pim.obj.ColorSpace[1]
        if isinstance(colorant, Array):
            colorant = colorant[0]
    except (AttributeError, IndexError, TypeError):
        return Ink.color  # conservative: we cannot prove it is achromatic
    return Ink.mono if colorant == Name.Black else Ink.color


class ImageInfo:
    """Information about an image found in a PDF.

    This gathers information from pikepdf and pdfminer.six, and is pickle-able
    so that it can be passed to a worker process, unlike objects from those
    libraries.
    """

    DPI_PREC = Decimal('1.000')

    _comp: int | None
    _name: str
    _enc: Encoding | None

    def __init__(
        self,
        *,
        name='',
        pdfimage: Object | None = None,
        inline: PdfInlineImage | None = None,
        shorthand=None,
        fill_ink: Ink | None = None,
    ):
        """Initialize an ImageInfo."""
        self._name = str(name)
        self._shorthand = shorthand
        self._fill_ink = fill_ink
        self.objgen = pdfimage.objgen if pdfimage is not None else None

        pim: PdfInlineImage | PdfImage

        if inline is not None:
            self._origin = 'inline'
            pim = inline
        elif isinstance(pdfimage, Stream):
            self._origin = 'xobject'
            pim = PdfImage(pdfimage)
        else:
            raise ValueError("Either pdfimage or inline must be set")

        self._width = pim.width
        self._height = pim.height
        # SMask is pretty much an alpha channel, but in PDF it's possible
        # for channel to have different dimensions than the image
        # itself. Some PDF writers use this to create a grayscale stencil
        # mask. For our purposes, the effective size is the size of the
        # larger component (image, smask or explicit mask). /Mask may also be
        # an Array (a color key mask), for which the NamePath lookup gives 0.
        for mask in (Name.SMask, Name.Mask):
            self._width = max(
                pim.obj.get_int(NamePath(mask, Name.Width), 0, coerce=True),
                self._width,
            )
            self._height = max(
                pim.obj.get_int(NamePath(mask, Name.Height), 0, coerce=True),
                self._height,
            )

        # If /ImageMask is true, then this image is a stencil mask
        # (Images that draw with this stencil mask will have a reference to
        # it in their /Mask, but we don't actually need that information)
        if pim.image_mask:
            self._type = 'stencil'
        else:
            self._type = 'image'

        self._bpc = int(pim.bits_per_component)
        if (
            len(pim.filters) == 2
            and pim.filters[0] == '/FlateDecode'
            and pim.filters[1] == '/DCTDecode'
        ):
            # Special case: FlateDecode followed by DCTDecode
            self._enc = Encoding.flate_jpeg
        else:
            try:
                self._enc = FRIENDLY_ENCODING.get(pim.filters[0])
            except IndexError:
                self._enc = None

        try:
            self._color = FRIENDLY_COLORSPACE.get(pim.colorspace or '')
        except NotImplementedError:
            self._color = None
        if self._enc == Encoding.jpeg2000:
            self._color = Colorspace.jpeg2000

        self._comp = None
        if self._color == Colorspace.icc and isinstance(pim, PdfImage):
            self._comp = self._init_icc(pim)
        else:
            if isinstance(self._color, Colorspace):
                self._comp = FRIENDLY_COMP.get(self._color)
            if (
                self._color == Colorspace.devn
                and isinstance(pim, PdfImage)
                and not pim.indexed
            ):
                colorants = pim.obj.ColorSpace[1]
                if isinstance(colorants, Array):
                    self._comp = len(colorants)
            # Bit of a hack... infer grayscale if component count is uncertain
            # but encoding only supports monochrome.
            if self._comp is None and self._enc in (Encoding.ccitt, Encoding.jbig2):
                self._comp = FRIENDLY_COMP[Colorspace.gray]

        self._one_bit_ink = None
        if self._bpc == 1:
            if pim.indexed:
                self._one_bit_ink = _palette_ink(pim)
            elif self._comp is not None and self._comp > 1:
                # One bit in each of several channels gives more than two colors
                self._one_bit_ink = Ink.color
            elif self._color in (Colorspace.sep, Colorspace.devn):
                self._one_bit_ink = _single_colorant_ink(pim)

    def _init_icc(self, pim: PdfImage):
        try:
            icc = pim.icc
        except UnsupportedImageTypeError as e:
            logger.warning(
                f"An image with a corrupt or unreadable ICC profile was found. "
                f"Output PDF may not match the input PDF visually: {e}. {self}"
            )
            return None
        # Check the ICC profile to determine actual colorspace
        if icc is None or not hasattr(icc, 'profile'):
            logger.warning(
                f"An image with an ICC profile but no ICC profile data was found. "
                f"The output PDF may not match the input PDF visually. {self}"
            )
            return None
        try:
            if icc.profile.xcolor_space == 'GRAY':
                return 1
            elif icc.profile.xcolor_space == 'CMYK':
                return 4
            else:
                return 3
        except AttributeError:
            return None

    @property
    def name(self):
        """Name of the image as it appears in the PDF."""
        return self._name

    @property
    def type_(self):
        """Type of image, either 'image' or 'stencil'."""
        return self._type

    @property
    def ink(self) -> Ink | None:
        """Color classification of stencil masks and some 1-bit images, else None.

        A stencil (image mask) is painted with the current fill color, and a
        1-bit indexed image with the two colors of its palette. This reports
        whether those are mono/gray/color so the rasterizer can choose a device
        that does not discard the distinction. An image with 1 bit in each of
        several channels is in color, and so is one with a single ink other than
        black. Other images return None.
        """
        return self._fill_ink if self._type == 'stencil' else self._one_bit_ink

    @property
    def width(self) -> int:
        """Width of the image in pixels."""
        return self._width

    @property
    def height(self) -> int:
        """Height of the image in pixels."""
        return self._height

    @property
    def bpc(self):
        """Bits per component."""
        return self._bpc

    @property
    def color(self):
        """Colorspace of the image."""
        return self._color if self._color is not None else '?'

    @property
    def comp(self):
        """Number of components/channels in the image."""
        return self._comp if self._comp is not None else '?'

    @property
    def enc(self):
        """Encoding of the image."""
        return self._enc if self._enc is not None else 'image'

    @property
    def renderable(self) -> bool:
        """Whether the image is renderable.

        Some PDFs in the wild have invalid images that are not renderable,
        due to unusual dimensions.

        Stencil masks are not also not renderable, since they are not
        drawn, but rather they control how rendering happens.
        """
        return (
            self.dpi.is_finite
            and self.width >= 0
            and self.height >= 0
            and self.type_ != 'stencil'
        )

    @property
    def dpi(self) -> Resolution:
        """Dots per inch of the image.

        Calculated based on where and how the image is drawn in the PDF.
        """
        return _get_dpi(self._shorthand, (self._width, self._height))

    @property
    def printed_area(self) -> float:
        """Physical area of the image in square inches."""
        if not self.renderable:
            return 0.0
        return float((self.width / self.dpi.x) * (self.height / self.dpi.y))

    def __repr__(self):
        """Return a string representation of the image."""
        return (
            f"<ImageInfo '{self.name}' {self.type_} {self.width}×{self.height} "
            f"{self.color} {self.comp} {self.bpc} {self.enc} {self.dpi}>"
        )


def _find_inline_images(contentsinfo: ContentsInfo) -> Iterator[ImageInfo]:
    """Find inline images in the contentstream."""
    for n, inline in enumerate(contentsinfo.inline_images):
        yield ImageInfo(
            name=f'inline-{n:02d}',
            shorthand=inline.shorthand,
            inline=inline.iimage,
            fill_ink=inline.fill_ink,
        )


def _drawn_xobjects(
    container: Object, contentsinfo: ContentsInfo, subtype: Name
) -> Iterator[tuple[Stream, list[XobjectSettings]]]:
    """Find the XObjects of one subtype that the container draws.

    Usually the container is a page, but it could also be a Form XObject.

    Generates each XObject with every drawing of it, since the object does
    not know its own name. Each name drawn is looked up as a Name, rather
    than matching the names of /XObject as text, since PDF names need not
    be valid UTF-8.
    """
    xobjects = container.get(RESOURCES_XOBJECT)
    if not isinstance(xobjects, Dictionary):
        return
    for draws in contentsinfo.name_index.values():
        candidate = xobjects.get(draws[0].resource_name)
        if isinstance(candidate, Stream) and candidate.get(Name.Subtype) == subtype:
            yield candidate, draws


def _find_regular_images(
    container: Object, contentsinfo: ContentsInfo
) -> Iterator[ImageInfo]:
    """Find images stored in the container's /Resources /XObject.

    Usually the container is a page, but it could also be a Form XObject
    that contains images.

    Generates images with their DPI at time of drawing.
    """
    for pdfimage, draws in _drawn_xobjects(container, contentsinfo, Name.Image):
        for draw in draws:
            if draw.stack_depth == 0 and _is_unit_square(draw.shorthand):
                # At least one PDF in the wild (and test suite) draws an image
                # when the graphics stack depth is 0, meaning that the image
                # gets drawn into a square of 1x1 PDF units (or 1/72",
                # or 0.35 mm).  The equivalent DPI will be >100,000.  Exclude
                # these from our DPI calculation for the page.
                continue

            yield ImageInfo(
                name=draw.name,
                pdfimage=pdfimage,
                shorthand=draw.shorthand,
                fill_ink=draw.fill_ink,
            )


#: How deeply Form XObjects may be nested before the rest are ignored.
MAX_FORM_NESTING = 64

#: How many times one page may draw Form XObjects before the rest are ignored.
MAX_FORM_DRAWS = 100_000


class _FormDraws:
    """Bounds the Form XObjects interpreted while examining one page.

    A Form XObject is interpreted every time it is drawn, because each drawing
    has its own transformation matrix. Left unchecked, a form that draws itself
    would never finish, and a chain of forms that each draw the next twice
    takes exponential time.
    """

    def __init__(self) -> None:
        self._active = ObjectSet()
        self._remaining = MAX_FORM_DRAWS

    def enter(self, form: Object) -> bool:
        """Return True if the form may be interpreted; pair with leave()."""
        if self._remaining <= 0:
            return False
        if len(self._active) >= MAX_FORM_NESTING or not self._active.add(form):
            return False  # nested too deeply, or the form is drawing itself
        self._remaining -= 1
        if self._remaining == 0:
            logger.warning(
                "A page draws Form XObjects more than %d times; the rest are "
                "ignored when examining the page.",
                MAX_FORM_DRAWS,
            )
        return True

    def leave(self, form: Object) -> None:
        self._active.discard(form)


def _find_form_xobject_images(
    pdf: Pdf,
    container: Object,
    contentsinfo: ContentsInfo,
    form_draws: _FormDraws | None = None,
):
    """Find any images that are in Form XObjects in the container.

    The container may be a page, or a parent Form XObject.

    """
    if form_draws is None:
        form_draws = _FormDraws()
    for form_xobject, draws in _drawn_xobjects(container, contentsinfo, Name.Form):
        for settings in draws:
            # Find images once for each time this Form XObject is drawn.
            # This could be optimized to cache the multiple drawing events
            # but in practice both Form XObjects and multiple drawing of the
            # same object are both very rare.
            ctm_shorthand = settings.shorthand
            # A Form XObject inherits the graphics state (including fill color)
            # in effect at the Do that draws it, so a mask painted with an
            # inherited gray/color fill must carry that classification inward.
            if not form_draws.enter(form_xobject):
                continue
            try:
                yield from _process_content_streams(
                    pdf=pdf,
                    container=form_xobject,
                    shorthand=ctm_shorthand,
                    initial_fill_ink=settings.fill_ink,
                    initial_text_render_mode=settings.text_render_mode,
                    initial_glyphless_font=settings.glyphless_font,
                    form_draws=form_draws,
                )
            finally:
                form_draws.leave(form_xobject)


def _process_content_streams(
    *,
    pdf: Pdf,
    container: Object,
    shorthand=None,
    initial_fill_ink=Ink.mono,
    initial_text_render_mode: int = 0,
    initial_glyphless_font: bool = False,
    form_draws: _FormDraws | None = None,
) -> Iterator[VectorMarker | TextMarker | ImageInfo]:
    """Find all individual instances of images drawn in the container.

    Usually the container is a page, but it may also be a Form XObject.

    On a typical page images are stored inline or as regular images
    in an XObject.

    Form XObjects may include inline images, XObject images,
    and recursively, other Form XObjects; and also vector graphic objects.

    Every instance of an image being drawn somewhere is flattened and
    treated as a unique image, since if the same image is drawn multiple times
    on one page it may be drawn at differing resolutions, and our objective
    is to find the resolution at which the page can be rastered without
    downsampling.

    """
    if container.get(Name.Type) == Name.Page and Name.Contents in container:
        initial_shorthand = shorthand or UNIT_SQUARE
    elif container.get(Name.Subtype) == Name.Form:
        # /Type is optional for XObjects, so recognize forms by /Subtype
        # Set the CTM to the state it was when the "Do" operator was
        # encountered that is drawing this instance of the Form XObject
        ctm = Matrix(shorthand) if shorthand else Matrix()

        # A Form XObject may provide its own matrix to map form space into
        # user space. Get this if one exists
        form_shorthand = container.get(Name.Matrix, Matrix())
        form_matrix = Matrix(form_shorthand)

        # Concatenate form matrix with CTM to ensure CTM is correct for
        # drawing this instance of the XObject
        ctm = form_matrix @ ctm
        initial_shorthand = ctm.shorthand
    else:
        return

    contentsinfo = _interpret_contents(
        container,
        initial_shorthand,
        initial_fill_ink,
        initial_text_render_mode,
        initial_glyphless_font,
    )

    if contentsinfo.found_vector:
        yield VectorMarker()
    if contentsinfo.found_visible_text:
        yield VisibleTextMarker(contentsinfo.visible_text_inks)
    elif contentsinfo.found_text:
        yield TextMarker()
    yield from _find_inline_images(contentsinfo)
    yield from _find_regular_images(container, contentsinfo)
    yield from _find_form_xobject_images(pdf, container, contentsinfo, form_draws)
