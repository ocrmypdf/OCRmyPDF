# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Rule on the existing text layer of each page of some PDFs.

    uv run python scripts/plausibility/survey.py [-l eng+fra] file.pdf ...

Prints one row per page with text, and a document summary per file.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pypdfium2 as pdfium

from ocrmypdf._plausibility._scorer import Scorer


def page_texts(path: Path, max_pages: int):
    """Yield page number and extracted text for the first pages of a PDF."""
    pdf = pdfium.PdfDocument(path)
    try:
        for i in range(min(len(pdf), max_pages)):
            textpage = pdf[i].get_textpage()
            # pdfium marks a hyphen at a line break with U+0002
            yield i + 1, textpage.get_text_bounded().replace('\x02', '')
    finally:
        pdf.close()


def main():
    """Score the text layer of each PDF and print a ruling per page."""
    parser = argparse.ArgumentParser()
    parser.add_argument('-l', '--languages', default='eng')
    parser.add_argument('--max-pages', type=int, default=20)
    parser.add_argument('-v', '--verbose', action='store_true')
    parser.add_argument('files', nargs='+', type=Path)
    args = parser.parse_args()
    scorer = Scorer(args.languages.split('+'))
    for path in args.files:
        try:
            pages = list(page_texts(path, args.max_pages))
        except Exception as e:
            print(f"{path.name}: {e}")
            continue
        doc = scorer.empty()
        rows = []
        for n, text in pages:
            lines = scorer.lines(text)
            if not lines:
                continue
            page = sum(lines, start=scorer.empty())
            doc = doc + page
            bad = [
                line
                for line, ev in zip(text.splitlines(), lines, strict=False)
                if ev.classify(context=page).verdict.value == 'not_text'
            ]
            rows.append((n, page.rule(), page.accuracy(), len(lines), bad, text))
        if not rows:
            continue
        print(f"{path.name}: {doc.rule()}  word accuracy {doc.accuracy()}")
        for n, r, acc, nlines, bad, text in rows:
            mark = '' if r.verdict.value == 'text' and r.low > 0.8 else '  <--'
            print(
                f"  p{n:<3} {r}  accuracy {acc}  "
                f"lines={nlines} bad_lines={len(bad)}{mark}"
            )
            if args.verbose and mark:
                print('      ' + ' '.join(text.split())[:160])


if __name__ == '__main__':
    main()
