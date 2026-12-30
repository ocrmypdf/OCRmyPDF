# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0
"""Bring the drawn appearance of form fields up to date with their values.

A form with ``/NeedAppearances`` asks the viewer to draw each field from its
value, so the appearance streams stored in the file may be missing, empty, or
show an earlier value. Ghostscript draws the stored appearance regardless.
"""

from __future__ import annotations

import io
import logging
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, NamePath, Pdf, Stream

from ocrmypdf.pdfa import _cid_font_is_embedded

log = logging.getLogger(__name__)

_MAX_FIELD_DEPTH = 32


@dataclass(frozen=True, slots=True)
class RefreshResult:
    """How many text and choice fields could be brought up to date."""

    updated: int = 0
    not_updated: int = 0


def needs_appearances(pdf: Pdf) -> bool:
    """Return True if the form asks viewers to draw fields from their values."""
    try:
        value = pdf.Root.get(NamePath.AcroForm.NeedAppearances)
    except (TypeError, ValueError):
        return False
    return isinstance(value, bool | pikepdf.Boolean) and bool(value)


def _field_type(widget: Dictionary) -> Name | None:
    """Get the type of a widget's field, which may be inherited."""
    node: object = widget
    for _ in range(_MAX_FIELD_DEPTH):
        if not isinstance(node, Dictionary):
            break
        if Name.FT in node:
            field_type = node.FT
            return field_type if isinstance(field_type, Name) else None
        node = node.get(Name.Parent)
    return None


def _text_widgets(pdf: Pdf) -> dict[tuple[int, int], Dictionary]:
    """Find the widgets of text and choice fields, by page and annotation index.

    Buttons are omitted. Their appearances are chosen by state rather than
    drawn from a value, and may be custom artwork.
    """
    widgets = {}
    for pageno, page in enumerate(pdf.pages):
        annots = page.obj.get(Name.Annots)
        if not isinstance(annots, Array):
            continue
        for index, annot in enumerate(annots):
            if (
                isinstance(annot, Dictionary)
                and annot.get(Name.Subtype) == Name.Widget
                and _field_type(annot) in (Name.Tx, Name.Ch)
            ):
                widgets[pageno, index] = annot
    return widgets


def _rebuild_with_pdfium(input_pdf: Path, pagenos: list[int]) -> bytes:
    """Have PDFium draw the fields on these pages, and return the new PDF."""
    from ocrmypdf.builtin_plugins import pypdfium

    with (
        pypdfium._pdfium_lock,
        closing(pypdfium._open_pdf_document(input_pdf)) as pdf,
    ):
        # PDFium draws fields from their values as it loads each page
        pypdfium._init_forms(pdf)
        for pageno in pagenos:
            pdf[pageno].close()
        rebuilt = io.BytesIO()
        pdf.save(rebuilt)
        return rebuilt.getvalue()


def _normal_appearance(widget: object) -> Stream | None:
    if not isinstance(widget, Dictionary):
        return None
    appearances = widget.get(Name.AP)
    if not isinstance(appearances, Dictionary):
        return None
    normal = appearances.get(Name.N)
    return normal if isinstance(normal, Stream) else None


def _uses_nonembedded_cid_font(appearance: Stream) -> bool:
    """Check for fonts that Ghostscript would substitute, perhaps garbling text."""
    resources = appearance.get(Name.Resources)
    fonts = resources.get(Name.Font) if isinstance(resources, Dictionary) else None
    if not isinstance(fonts, Dictionary):
        return False
    return any(
        isinstance(font, Dictionary)
        and font.get(Name.Subtype) == Name.Type0
        and not _cid_font_is_embedded(font)
        for font in fonts.as_dict().values()
    )


def refresh_appearances(input_pdf: Path, pdf: Pdf) -> RefreshResult:
    """Redraw text and choice fields from their values, if the form asks for it.

    Args:
        input_pdf: The file that ``pdf`` was opened from.
        pdf: The open PDF, whose annotations are modified in place.
    """
    from ocrmypdf.builtin_plugins import pypdfium

    if not needs_appearances(pdf):
        return RefreshResult()
    widgets = _text_widgets(pdf)
    if not widgets:
        return RefreshResult()
    if pypdfium.pdfium is None:
        log.debug("pypdfium2 is not available to draw form fields")
        return RefreshResult(not_updated=len(widgets))

    updated = 0
    try:
        data = _rebuild_with_pdfium(input_pdf, sorted({n for n, _ in widgets}))
        with pikepdf.open(io.BytesIO(data), conversion_mode='explicit') as rebuilt:
            rebuilt_widgets = _text_widgets(rebuilt)
            for where, widget in widgets.items():
                appearance = _normal_appearance(rebuilt_widgets.get(where))
                if appearance is None or _uses_nonembedded_cid_font(appearance):
                    continue
                widget.AP = Dictionary(N=pdf.copy_foreign(appearance))
                updated += 1
    except (pypdfium.pdfium.PdfiumError, pikepdf.PdfError) as e:
        log.debug("Could not draw form fields from their values: %s", e)
    return RefreshResult(updated=updated, not_updated=len(widgets) - updated)


def warn_not_updated(result: RefreshResult) -> None:
    """Tell the user if any field may not show its current value."""
    if result.not_updated:
        log.warning(
            "The input PDF asks viewers to draw its form fields from their "
            "values, but %d field(s) could not be drawn. In the output, their "
            "values may be missing or out of date.",
            result.not_updated,
        )
