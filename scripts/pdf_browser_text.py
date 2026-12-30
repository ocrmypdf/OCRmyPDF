# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Show the text that web browsers' built-in PDF viewers extract from a PDF.

Text extractors group glyphs into words, lines and reading order by their own
rules, so a text layer that pdftotext (poppler) reads well may come out
differently elsewhere. This opens a PDF in the real viewers of headless browsers
- Chromium (PDFium) and Firefox (pdf.js) - and copies text the way a user does:
by selecting it and pressing Ctrl+C.

Playwright is not a project dependency. Run with:

    uv run --with playwright python -m playwright install --no-shell chromium firefox
    uv run --with playwright python scripts/pdf_browser_text.py output.pdf

Select all, and save a picture of what each viewer highlights:

    ... scripts/pdf_browser_text.py output.pdf --screenshot-dir shots/

Drag the mouse along one line of page 2, from one point to another. Coordinates
are PDF points from the top left corner of the page as displayed:

    ... scripts/pdf_browser_text.py output.pdf --page 2 --drag 72,100,540,108
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Annotated, Literal

import cyclopts
import pikepdf
from playwright.sync_api import Browser, Page, Playwright, sync_playwright

BrowserName = Literal['chromium', 'firefox']
Box = tuple[float, float, float, float]

TIMEOUT_MS = 30_000

app = cyclopts.App(help=__doc__, help_format='plaintext')


@contextmanager
def _serve(pdf: Path) -> Iterator[str]:
    """Serve one PDF on localhost; browsers may download file:// PDFs instead."""
    data = pdf.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            found = self.path == '/document.pdf'
            self.send_response(200 if found else 404)
            self.send_header('Content-Type', 'application/pdf')
            self.send_header('Content-Length', str(len(data) if found else 0))
            self.end_headers()
            if found:
                self.wfile.write(data)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/document.pdf'
        finally:
            server.shutdown()


def _launch(playwright: Playwright, name: BrowserName) -> Browser:
    if name == 'chromium':
        # The default headless shell has no PDF viewer; the full browser does.
        return playwright.chromium.launch(channel='chromium')
    # Playwright turns pdf.js off so that PDFs download.
    return playwright.firefox.launch(firefox_user_prefs={'pdfjs.disabled': False})


def _open_chromium(page: Page, url: str, pageno: int) -> Box:
    """Open the PDF and return the page's box on screen."""
    page.goto(f'{url}#page={pageno}&view=Fit')
    deadline = time.monotonic() + TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        for frame in page.frames:
            if not frame.url.startswith('chrome-extension://'):
                continue
            rect = frame.evaluate(
                """(index) => {
                    const viewer = document.querySelector('pdf-viewer');
                    if (viewer?.loadState_ !== 'success' || !viewer.viewport_)
                        return null;
                    const r = viewer.viewport_.getPageScreenRect(index);
                    const o = viewer.shadowRoot.querySelector('#plugin')
                        ?.getBoundingClientRect() ?? {x: 0, y: 0};
                    return [r.x + o.x, r.y + o.y, r.width, r.height];
                }""",
                pageno - 1,
            )
            if rect:
                page.wait_for_timeout(500)  # let the plugin paint
                return tuple(rect)
        page.wait_for_timeout(100)
    raise TimeoutError("Chromium's PDF viewer did not load the file")


def _open_firefox(page: Page, url: str, pageno: int) -> Box:
    """Open the PDF and return the page's box on screen."""
    page.goto(f'{url}#page={pageno}&zoom=page-fit')
    sheet = page.locator(f'.page[data-page-number="{pageno}"]')
    # pdf.js adds this element once the page's text layer is complete
    sheet.locator('.textLayer .endOfContent').wait_for(state='attached')
    page.wait_for_timeout(300)
    box = sheet.locator('.textLayer').bounding_box()
    assert box is not None
    return box['x'], box['y'], box['width'], box['height']


def _highlight_firefox(page: Page, pageno: int) -> None:
    """Highlight the page's text, which pdf.js does not do on select all."""
    page.evaluate(
        """(pageno) => getSelection().selectAllChildren(document.querySelector(
            `.page[data-page-number="${pageno}"] .textLayer`))""",
        pageno,
    )
    page.wait_for_timeout(200)


def _clipboard(page: Page) -> str:
    """Return the clipboard's text by pasting it into a scratch page.

    navigator.clipboard.readText() waits forever for a permission prompt in
    headless Firefox. Copying is asynchronous, so retry while nothing arrives.
    """
    scratch = page.context.new_page()
    scratch.set_content('<textarea></textarea>')
    box = scratch.locator('textarea')
    for _ in range(20):
        box.focus()
        scratch.keyboard.press('ControlOrMeta+KeyV')
        scratch.wait_for_timeout(150)
        if text := box.input_value():
            return text
    return ''


def _displayed_size(pdf: Path, pageno: int) -> tuple[float, float]:
    with pikepdf.open(pdf) as doc:
        if not 1 <= pageno <= len(doc.pages):
            raise ValueError(f"{pdf} has no page {pageno}")
        page = doc.pages[pageno - 1]
        left, bottom, right, top = (float(v) for v in page.cropbox)
        rotate = int(page.obj.get('/Rotate', 0))
    width, height = abs(right - left), abs(top - bottom)
    return (height, width) if rotate % 180 else (width, height)


def browser_text(
    playwright: Playwright,
    name: BrowserName,
    pdf: Path,
    *,
    pageno: int = 1,
    drag: Box | None = None,
    screenshot: Path | None = None,
) -> str:
    """Select text in a browser's PDF viewer and return what it copies."""
    page_width, page_height = _displayed_size(pdf, pageno)
    browser = _launch(playwright, name)
    try:
        # A tall window, so that a whole page fits at a legible size
        context = browser.new_context(viewport={'width': 1300, 'height': 1600})
        context.set_default_timeout(TIMEOUT_MS)
        page = context.new_page()
        with _serve(pdf) as url:
            open_viewer = _open_chromium if name == 'chromium' else _open_firefox
            left, top, width, height = open_viewer(page, url, pageno)
            sx, sy = width / page_width, height / page_height
            if drag:
                x0, y0, x1, y1 = drag
                page.mouse.move(left + x0 * sx, top + y0 * sy)
                page.mouse.down()
                page.mouse.move(left + x1 * sx, top + y1 * sy, steps=20)
                page.mouse.up()
            else:
                page.mouse.click(left + 3, top + 3)  # focus the document
                page.keyboard.press('ControlOrMeta+KeyA')
            page.wait_for_timeout(300)
            page.keyboard.press('ControlOrMeta+KeyC')
            text = _clipboard(page).replace('\r\n', '\n')
            if screenshot:
                page.bring_to_front()
                if name == 'firefox' and not drag:
                    _highlight_firefox(page, pageno)
                page.screenshot(path=screenshot)
            return text
    finally:
        browser.close()


def _parse_drag(value: str | None) -> Box | None:
    if value is None:
        return None
    x0, y0, x1, y1 = (float(v) for v in value.split(','))
    return x0, y0, x1, y1


@app.default
def main(
    pdf: Path,
    *,
    browser: Annotated[
        tuple[BrowserName, ...], cyclopts.Parameter(help="Browser; repeatable.")
    ] = ('chromium', 'firefox'),
    page: Annotated[
        int, cyclopts.Parameter(help="Page to show, for --drag and screenshots.")
    ] = 1,
    drag: Annotated[
        str | None,
        cyclopts.Parameter(help="Drag from X0,Y0 to X1,Y1 instead of selecting all."),
    ] = None,
    screenshot_dir: Annotated[
        Path | None, cyclopts.Parameter(help="Save pictures of the selection here.")
    ] = None,
):
    """Print the text each browser copies from PDF."""
    if screenshot_dir:
        screenshot_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        for name in browser:
            text = browser_text(
                playwright,
                name,
                pdf,
                pageno=page,
                drag=_parse_drag(drag),
                screenshot=(
                    screenshot_dir / f'{pdf.stem}-{name}.png'
                    if screenshot_dir
                    else None
                ),
            )
            print(f'===== {name} =====', file=sys.stderr, flush=True)
            print(text, flush=True)


if __name__ == '__main__':
    app()
