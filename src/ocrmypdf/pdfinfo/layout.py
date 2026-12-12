# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 Aschenbath
# SPDX-License-Identifier: MPL-2.0
"""Detailed text position and layout analysis, building on pdfminer.six."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator, Mapping
from os import PathLike
from pathlib import Path
from typing import Any, BinaryIO

import pdfminer
import pdfminer.encodingdb
import pdfminer.pdfdevice
import pdfminer.pdfinterp
import uharfbuzz as hb
from pdfminer.converter import PDFLayoutAnalyzer
from pdfminer.layout import LAParams, LTChar, LTPage, LTTextBox
from pdfminer.pdfcolor import PDFColorSpace
from pdfminer.pdfdevice import PDFTextSeq
from pdfminer.pdfdocument import PDFTextExtractionNotAllowed
from pdfminer.pdffont import (
    FONT_METRICS,
    FontWidthDict,
    PDFCIDFont,
    PDFFont,
    PDFSimpleFont,
    PDFTrueTypeFont,
    PDFType1Font,
    PDFUnicodeNotDefined,
)
from pdfminer.pdfinterp import PDFGraphicState, PDFResourceManager, PDFTextState
from pdfminer.pdfpage import PDFPage
from pdfminer.pdftypes import dict_value, int_value, list_value, num_value, resolve1
from pdfminer.psexceptions import PSException
from pdfminer.psparser import LIT, PSLiteral, literal_name
from pdfminer.utils import Matrix, bbox2str, matrix2str

from ocrmypdf.exceptions import EncryptedPdfError, InputFileError
from ocrmypdf.pdfinfo._symbol_encodings import (
    BUILTIN_ENCODINGS,
    glyph_to_unicode,
    glyph_width,
)

if sys.version_info >= (3, 13):
    from warnings import deprecated
else:
    from typing_extensions import deprecated

STRIP_NAME = re.compile(r'[0-9]+')


# Font descriptor flags, ISO 32000-2 Table 121
FLAG_SYMBOLIC = 1 << 2
FLAG_NONSYMBOLIC = 1 << 5

# Standard fonts that have their own built-in encoding
SYMBOLIC_STANDARD_FONTS = frozenset({'Symbol', 'ZapfDingbats'})


def _is_embedded(spec: Mapping[str, Any]) -> bool:
    """Check if a font dictionary embeds its font program."""
    descriptor = dict_value(spec.get('FontDescriptor', {}))
    return any(key in descriptor for key in ('FontFile', 'FontFile2', 'FontFile3'))


def _has_unknown_encoding(font: PDFSimpleFont, spec: Mapping[str, Any]) -> bool:
    """Check if there is no way to know which characters a font's codes stand for.

    When a font has neither ToUnicode nor Encoding, pdfminer.six assumes that it
    uses StandardEncoding or WinAnsiEncoding. ISO 32000-2 9.6.5 and 9.10.2 only
    support that assumption for fonts that select glyphs by name using a known
    encoding. Otherwise the encoding is whatever is built in to the font program.
    """
    if font.unicode_map or 'Encoding' in spec:
        return False
    if not isinstance(font, PDFType1Font):
        return True  # Type 3 fonts have no built-in encoding
    if 'FontFile' in font.descriptor:
        return False  # pdfminer.six read the encoding from the Type 1 font program
    if font.basefont in FONT_METRICS:
        # Not only is the encoding known; pdfminer.six looks up the widths of these
        # fonts by character, so without a mapping all text would have zero width
        return False
    if isinstance(font, PDFTrueTypeFont) or _is_embedded(spec):
        return True
    return font.flags & (FLAG_SYMBOLIC | FLAG_NONSYMBOLIC) != FLAG_NONSYMBOLIC


def _use_builtin_encoding(font: PDFType1Font, spec: Mapping[str, Any]) -> None:
    """Give a Symbol or ZapfDingbats font its built-in encoding and widths."""
    basefont = font.basefont
    if _is_embedded(spec):
        # The embedded font program may be encoded in some other way. pdfminer.six
        # uses the standard font's widths by character; use the font's own.
        first = int_value(spec.get('FirstChar', 0))
        widths = list_value(spec.get('Widths', []))
        font.widths = {
            code: num_value(width) for code, width in enumerate(widths, start=first)
        }
        if not font.unicode_map and 'Encoding' not in spec:
            font.cid2unicode = {}
        return

    encoding = resolve1(spec.get('Encoding', {}))
    if not isinstance(encoding, dict) or 'BaseEncoding' in encoding:
        return  # An explicit base encoding replaces the built-in encoding
    glyphs = dict(BUILTIN_ENCODINGS[basefont])
    code = 0
    for item in map(resolve1, list_value(encoding.get('Differences', []))):
        if isinstance(item, int):
            code = item
        elif isinstance(item, PSLiteral):
            glyphs[code] = str(literal_name(item))
            code += 1

    cid2unicode: dict[int, str] = {}
    code_widths: FontWidthDict = {}
    for code, glyph in glyphs.items():
        if (char := glyph_to_unicode(basefont, glyph)) is not None:
            cid2unicode[code] = char
        if (width := glyph_width(basefont, glyph)) is not None:
            code_widths[code] = width
    font.cid2unicode = cid2unicode
    font.widths = code_widths


def _use_typographic_descent(font: PDFCIDFont) -> None:
    """Correct a descent copied from the font-wide glyph bounds (#1038)."""
    # pdfminer places a one-em box starting at Descent. Some producers use
    # the extremes of FontBBox for both metrics, so the mask for --redo-ocr
    # misses the tops of letters and can cover content below the line.
    if (
        font.is_vertical()
        or font.descent != font.bbox[1]
        or font.ascent != font.bbox[3]
        or font.ascent - font.descent <= 1000
        or not hasattr(font, 'fontfile')
    ):
        return
    # pdfminer already decoded the embedded TrueType program for this font.
    face = hb.Face(font.fontfile.get_data())
    if not face.glyph_count:
        return
    extents = hb.Font(face).get_font_extents('ltr')
    descent = 1000 * extents.descender / face.upem
    if font.descent < descent < 0:
        font.descent = descent


class LayoutResourceManager(PDFResourceManager):
    """Create fonts that only map characters to Unicode if the mapping is known.

    Other users of pdfminer.six in this process must not be affected, so this
    adjusts individual font objects rather than pdfminer.six's classes.
    """

    def get_font(self, objid: object, spec: Mapping[str, object]) -> PDFFont:
        """Get a font from the cache or create it from its font dictionary."""
        if objid and objid in self._cached_fonts:
            return self._cached_fonts[objid]
        font = super().get_font(objid, spec)
        if isinstance(font, PDFType1Font) and font.basefont in SYMBOLIC_STANDARD_FONTS:
            _use_builtin_encoding(font, spec)
        elif isinstance(font, PDFSimpleFont) and _has_unknown_encoding(font, spec):
            # Replace, don't clear: this dict is shared by all fonts
            font.cid2unicode = {}
        elif isinstance(font, PDFCIDFont) and spec.get('Subtype') is LIT(
            'CIDFontType2'
        ):
            _use_typographic_descent(font)
        return font


def _is_undefined_char(s: str) -> bool:
    """Check if a string is an undefined character."""
    return s.startswith('(cid:') and s.endswith(')')


class LTStateAwareChar(LTChar):
    """A subclass of LTChar that tracks text render mode at time of drawing."""

    __slots__ = (
        'rendermode',
        '_text',
        'matrix',
        'fontname',
        'adv',
        'upright',
        'size',
        'width',
        'height',
        'bbox',
        'x0',
        'x1',
        'y0',
        'y1',
    )

    def __init__(
        self,
        matrix: Matrix,
        font: PDFFont,
        fontsize: float,
        scaling: float,
        rise: float,
        text: str,
        textwidth: float,
        textdisp: float | tuple[float | None, float],
        ncs: PDFColorSpace,
        graphicstate: PDFGraphicState,
        textstate: PDFTextState,
    ) -> None:
        """Initialize."""
        super().__init__(
            matrix,
            font,
            fontsize,
            scaling,
            rise,
            text,
            textwidth,
            textdisp,
            ncs,
            graphicstate,
        )
        self.rendermode = textstate.render

    def is_compatible(self, obj: object) -> bool:
        """Check if characters can be combined into a textline.

        We consider characters compatible if:
            - the Unicode mapping is known, and both have the same render mode
            - the Unicode mapping is unknown but both are part of the same font
        """
        # pylint: disable=protected-access
        if not isinstance(obj, LTStateAwareChar):
            return False
        both_unicode_mapped = not _is_undefined_char(
            self._text
        ) and not _is_undefined_char(obj._text)
        if both_unicode_mapped:
            return self.rendermode == obj.rendermode
        return self.fontname == obj.fontname and self.rendermode == obj.rendermode

    def get_text(self) -> str:
        """Get text from this character."""
        if _is_undefined_char(self._text):
            return '\ufffd'  # standard 'Unknown symbol'
        return self._text

    def __repr__(self) -> str:
        """Return a string representation of this object."""
        return (
            f"<{self.__class__.__name__} "
            f"{bbox2str(self.bbox)} "
            f"matrix={matrix2str(self.matrix)} "
            f"rendermode={self.rendermode!r} "
            f"font={self.fontname!r} "
            f"adv={self.adv} "
            f"text={self.get_text()!r}>"
        )


class TextPositionTracker(PDFLayoutAnalyzer):
    """A page layout analyzer that pays attention to text visibility."""

    textstate: PDFTextState

    def __init__(
        self,
        rsrcmgr: PDFResourceManager,
        pageno: int = 1,
        laparams: LAParams | None = None,
    ):
        """Initialize the layout analyzer."""
        super().__init__(rsrcmgr, pageno, laparams)
        self.result: LTPage | None = None

    def begin_page(self, page: PDFPage, ctm: Matrix) -> None:
        """Begin processing of a page."""
        super().begin_page(page, ctm)
        self.cur_item = LTPage(self.pageno, page.mediabox)

    def end_page(self, page: PDFPage) -> None:
        """End processing of a page."""
        assert not self._stack, str(len(self._stack))
        assert isinstance(self.cur_item, LTPage), str(type(self.cur_item))
        if self.laparams is not None:
            self.cur_item.analyze(self.laparams)
        self.pageno += 1
        self.receive_layout(self.cur_item)

    def render_string(
        self,
        textstate: PDFTextState,
        seq: PDFTextSeq,
        ncs: PDFColorSpace,
        graphicstate: PDFGraphicState,
    ) -> None:
        """Respond to render string event by updating text state."""
        self.textstate = textstate.copy()
        super().render_string(self.textstate, seq, ncs, graphicstate)

    def render_char(
        self,
        matrix: Matrix,
        font: PDFFont,
        fontsize: float,
        scaling: float,
        rise: float,
        cid: int,
        ncs: PDFColorSpace,
        graphicstate: PDFGraphicState,
    ) -> float:
        """Respond to render char event by updating text state."""
        try:
            text = font.to_unichr(cid)
            assert isinstance(text, str), str(type(text))
        except PDFUnicodeNotDefined:
            text = self.handle_undefined_char(font, cid)
        textwidth = font.char_width(cid)
        textdisp = font.char_disp(cid)
        item = LTStateAwareChar(
            matrix,
            font,
            fontsize,
            scaling,
            rise,
            text,
            textwidth,
            textdisp,
            ncs,
            graphicstate,
            self.textstate,
        )
        self.cur_item.add(item)
        return item.adv

    def receive_layout(self, ltpage: LTPage) -> None:
        """Receive layout handler."""
        self.result = ltpage

    def get_result(self) -> LTPage | None:
        """Get the result of the analysis."""
        return self.result


@deprecated('Deprecated since 16.6.0; use PdfMinerState instead.')
def get_page_analysis(
    infile: PathLike, pageno: int, pscript5_mode: bool
) -> LTPage | None:
    """Get the page analysis for a given page.

    The pscript5_mode argument has no effect and is accepted for compatibility.
    """
    rman = LayoutResourceManager(caching=True)
    disable_boxes_flow = None
    dev = TextPositionTracker(
        rman,
        laparams=LAParams(
            all_texts=True, detect_vertical=True, boxes_flow=disable_boxes_flow
        ),
    )
    interp = pdfminer.pdfinterp.PDFPageInterpreter(rman, dev)

    try:
        with Path(infile).open('rb') as f:
            page_iter = PDFPage.get_pages(f, pagenos=[pageno], maxpages=0)
            page = next(page_iter, None)
            if page is None:
                raise InputFileError(
                    f"pdfminer could not process page {pageno} (counting from 0)."
                )
            interp.process_page(page)
    except PDFTextExtractionNotAllowed as e:
        raise EncryptedPdfError() from e

    return dev.get_result()


class PdfMinerState:
    """Provide a context manager for using pdfminer.six.

    This ensures that the file is closed. It also provides a cache of pages
    from the PDF so that they can be reused if needed, to improve performance.
    """

    def __init__(self, infile: Path, pscript5_mode: bool = False) -> None:
        """Initialize the context manager.

        Args:
            infile: The path to the PDF file to be analyzed.
            pscript5_mode: Has no effect; accepted for compatibility.
        """
        self.infile = infile
        self.rman = LayoutResourceManager(caching=True)
        self.disable_boxes_flow = None
        self.page_iter: Iterator[PDFPage] | None = None
        self.page_cache: list[PDFPage] = []
        self.file: BinaryIO | None = None

    def __enter__(self):
        """Enter the context manager."""
        self.file = Path(self.infile).open('rb')
        self.page_iter = PDFPage.get_pages(self.file)
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        """Exit the context manager."""
        if self.file:
            self.file.close()

    def get_page_analysis(self, pageno: int) -> LTPage | None:
        """Get the page analysis for a given page.

        Raises:
            EncryptedPdfError: If the PDF does not permit text extraction.
            InputFileError: If pdfminer.six cannot process the page.
        """
        try:
            return self._get_page_analysis(pageno)
        except PDFTextExtractionNotAllowed as e:
            raise EncryptedPdfError() from e
        except PSException as e:
            raise InputFileError(
                f"pdfminer could not process page {pageno} (counting from 0): {e}"
            ) from e

    def _get_page_analysis(self, pageno: int) -> LTPage | None:
        assert self.page_iter is not None, "must be used as a context manager"
        while len(self.page_cache) <= pageno:
            try:
                self.page_cache.append(next(self.page_iter))
            except StopIteration:
                raise InputFileError(
                    f"pdfminer did not find page {pageno} in the input file."
                ) from None
        page = self.page_cache[pageno]
        if not page:
            raise InputFileError(
                f"pdfminer could not process page {pageno} (counting from 0)."
            )
        dev = TextPositionTracker(
            self.rman,
            laparams=LAParams(
                all_texts=True, detect_vertical=True, boxes_flow=self.disable_boxes_flow
            ),
        )
        interp = pdfminer.pdfinterp.PDFPageInterpreter(self.rman, dev)

        interp.process_page(page)

        return dev.get_result()


def get_text_boxes(obj) -> Iterator[LTTextBox]:
    """Get the text boxes attached to the current node."""
    for child in obj:
        if isinstance(child, (LTTextBox)):
            yield child
        else:
            try:
                yield from get_text_boxes(child)
            except TypeError:
                continue
