# SPDX-FileCopyrightText: 2026 Abdullah Naeem
# SPDX-License-Identifier: MPL-2.0

"""The JSON sidecar, which keeps OCR text apart from page status."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ocrmypdf._version import __version__

if TYPE_CHECKING:
    from ocrmypdf._jobcontext import PdfContext

SCHEMA_VERSION = 1
"""Increase this when a change could break programs that read the JSON sidecar."""


class PageStatus(StrEnum):
    """What happened to a page."""

    ocr = 'ocr'
    """OCR ran. The text may be empty."""

    skipped = 'skipped'
    """OCR was not wanted for this page, or there was nothing to recognize."""

    has_text = 'has_text'
    """Not OCRed because the page already had text."""

    too_big = 'too_big'
    """Not OCRed because the page image was too large."""

    timeout = 'timeout'
    """The OCR engine ran out of time."""


@dataclass(frozen=True, slots=True)
class PageOutcome:
    """What happened to a page that did not simply get OCRed."""

    status: PageStatus
    reason: str | None = None


def _outcome_file(output_text: Path) -> Path:
    return output_text.with_name(output_text.name + '.outcome.json')


def record_outcome(
    output_text: Path, status: PageStatus, reason: str | None = None
) -> None:
    """Note that the text file has a placeholder in it, not recognized text.

    This is a file next to the text file, so that it also works when a plugin
    wraps the function that calls Tesseract.
    """
    _outcome_file(output_text).write_text(
        json.dumps({'status': status, 'reason': reason}), encoding='utf-8'
    )


def read_outcome(output_text: Path) -> PageOutcome | None:
    """Return what record_outcome() noted, or None if the text is real."""
    try:
        noted = json.loads(_outcome_file(output_text).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    return PageOutcome(PageStatus(noted['status']), noted['reason'])


def _finite(value: float | None) -> float | None:
    """Replace infinity, which JSON cannot represent, with None for no limit."""
    return value if value is None or isfinite(value) else None


def _page_entry(
    pageno: int, text_file: Path | None, outcome: PageOutcome | None
) -> dict[str, Any]:
    text = None
    if outcome is None:
        outcome = PageOutcome(PageStatus.ocr)
        # Some versions of Tesseract add a form feed at the end
        text = text_file.read_text(encoding='utf-8') if text_file else ''
        text = text.removesuffix('\f')
    elif outcome.status == PageStatus.ocr:
        text = ''
    return {
        'page': pageno + 1,
        'status': outcome.status,
        'reason': outcome.reason,
        'text': text,
    }


def write_json_sidecar(
    txt_files: Sequence[Path | None],
    outcomes: Sequence[PageOutcome | None],
    context: PdfContext,
) -> Path:
    """Write one entry for every input page, with the text and status kept apart."""
    options = context.options
    pages = cast('set[int] | None', options.pages)  # validation parsed the string
    engine = context.plugin_manager.get_ocr_engine(options=options)
    version = str(engine.version())  # some plugins return a Version object
    document = {
        'schema_version': SCHEMA_VERSION,
        'ocrmypdf_version': __version__,
        'ocr_engine': {
            'name': str(engine).removesuffix(version).rstrip(),
            'version': version,
        },
        'languages': options.languages,
        'page_count': len(txt_files),
        'parameters': {
            'pages': sorted(n + 1 for n in pages) if pages else None,
            'mode': options.mode,
            'skip_big': _finite(options.skip_big),
            'tesseract_timeout': _finite(options.tesseract.timeout),
        },
        'pages': [
            _page_entry(pageno, text_file, outcome)
            for pageno, (text_file, outcome) in enumerate(
                zip(txt_files, outcomes, strict=True)
            )
        ],
    }
    output_file = context.get_path('sidecar.json')
    with output_file.open('w', encoding='utf-8') as stream:
        json.dump(document, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    return output_file
