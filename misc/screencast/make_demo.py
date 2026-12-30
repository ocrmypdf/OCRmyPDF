#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0
"""Generate the README demo animation, misc/screencast/demo.svg.

The demo is built from a script rather than a screen recording so it can be
reproduced and modified:

1. A "scanned" multilingual Hello World page is rendered and saved as an
   image-only PDF.
2. The real ``ocrmypdf`` is run on it inside a pseudo-terminal of fixed size,
   and the terminal screen is captured as it changes.
3. The OCR'd output is inspected with Poppler (``pdftoppm``, ``pdftotext``) to
   get a picture of the page and the positions of the words OCRmyPDF added.
4. Everything is assembled into one self-contained animated SVG: a PDF viewer
   that cannot find any text in the scan, the terminal session, then the same
   viewer searching, selecting and copying text in the OCR'd file.

Run from the repository root:

    uv run --with pyte python misc/screencast/make_demo.py

Requires rsvg-convert, Poppler, Tesseract with the language packs listed in
LANGUAGES, and Noto Sans fonts (including CJK, Devanagari, Arabic, Hebrew).
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import io
import os
import pty
import random
import select
import shlex
import struct
import subprocess
import tempfile
import termios
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

import img2pdf
import pyte
from PIL import Image, ImageChops, ImageFilter, ImageFont

HERE = Path(__file__).resolve().parent

# --- The scanned page --------------------------------------------------------

# (greeting, font) in reading order, laid out in a grid of COLUMNS columns.
GREETINGS = [
    ('Hello!', 'Noto Sans'),
    ('Bonjour!', 'Noto Sans'),
    ('¡Hola!', 'Noto Sans'),
    ('Grüß Gott!', 'Noto Sans'),
    ('Привет!', 'Noto Sans'),
    ('Γειά σου!', 'Noto Sans'),
    ('你好！', 'Noto Sans CJK SC'),
    ('こんにちは', 'Noto Sans CJK JP'),
    ('안녕하세요', 'Noto Sans CJK KR'),
    ('नमस्ते', 'Noto Sans Devanagari'),
    ('مرحبا', 'Noto Sans Arabic'),
    ('שלום', 'Noto Sans Hebrew'),
]
COLUMNS = 3
PAGE_IN = (7, 5)  # page size in inches
SCAN_DPI = 300
SCAN_BLUR = 0.5
SCAN_TILT = -0.4
SCAN_SEED = 1299
SCAN_GRAIN = 0.06

# Tesseract picks a language per word from this list. Order matters: with ara
# later in the list, the Arabic greeting is misread as Latin glyphs.
LANGUAGES = 'eng+ara+fra+spa+deu+rus+ell+chi_sim+jpn+kor+hin+heb'

INPUT_NAME = 'hello.pdf'
OUTPUT_NAME = 'hello-ocr.pdf'

# --- The terminal ------------------------------------------------------------

TERM_COLS = 62
TERM_ROWS = 15
PROMPT = '$ '
# Typed at the prompt, and also run exactly as typed (minus the "ocrmypdf")
COMMAND_LINES = [
    f'ocrmypdf {INPUT_NAME} {OUTPUT_NAME} \\',
    f'  -l {LANGUAGES}',
]
TYPE_DELAY = 0.045  # seconds per typed character
MAX_IDLE = 0.5  # compress pauses in program output to at most this long
MIN_FRAME = 0.1  # merge screen updates closer together than this


def make_scan(workdir: Path) -> Path:
    """Render the greetings and degrade them slightly to look like a scan."""
    w, h = PAGE_IN[0] * 100, PAGE_IN[1] * 100
    rows = -(-len(GREETINGS) // COLUMNS)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{PAGE_IN[0]}in" '
        f'height="{PAGE_IN[1]}in" viewBox="0 0 {w} {h}">',
        f'<rect width="{w}" height="{h}" fill="white"/>',
    ]
    for i, (text, font) in enumerate(GREETINGS):
        col, row = i % COLUMNS, i // COLUMNS
        x = w * (col + 0.5) / COLUMNS
        y = 60 + (h - 90) * (row + 0.5) / rows
        parts.append(
            f'<text x="{x:.0f}" y="{y:.0f}" text-anchor="middle" '
            f'font-family="{font}" font-size="34" fill="#151515">'
            f'{escape(text)}</text>'
        )
    parts.append('</svg>')
    svg = workdir / 'page.svg'
    svg.write_text(''.join(parts), encoding='utf-8')
    png = workdir / 'page.png'
    subprocess.run(
        [
            'rsvg-convert',
            '-d',
            str(SCAN_DPI),
            '-p',
            str(SCAN_DPI),
            '-b',
            'white',
            str(svg),
            '-o',
            str(png),
        ],
        check=True,
    )

    # Off-white paper, a slight tilt, softened edges and some grain.
    im = Image.open(png).convert('L')
    im = im.rotate(SCAN_TILT, resample=Image.Resampling.BICUBIC, fillcolor=255)
    im = im.filter(ImageFilter.GaussianBlur(SCAN_BLUR))
    grain = random.Random(SCAN_SEED).randbytes(im.width * im.height)
    noise = Image.frombytes('L', im.size, grain).filter(ImageFilter.GaussianBlur(0.7))
    im = Image.blend(im, noise, SCAN_GRAIN)
    im = im.point(lambda v: 30 + v * 205 // 255)  # paper ~235, ink ~40

    # Lighting falls off toward the corners, and the lid casts a shadow along
    # the left edge. Both stay clear of the text so they do not affect OCR.
    shade = Image.new('L', (64, 48))
    shade.putdata(
        [
            round(255 - 22 * ((x / 63 - 0.5) ** 2 + (y / 47 - 0.5) ** 2) * 2)
            - max(0, 70 - 35 * x)
            for y in range(48)
            for x in range(64)
        ]
    )
    im = ImageChops.multiply(im, shade.resize(im.size, Image.Resampling.BICUBIC))
    scan = workdir / 'scan.png'
    im.save(scan, dpi=(SCAN_DPI, SCAN_DPI))

    pdf = workdir / INPUT_NAME
    pdf.write_bytes(img2pdf.convert(str(scan)))
    return pdf


# --- Terminal capture --------------------------------------------------------


@dataclass(frozen=True)
class Span:
    text: str
    fg: str
    bold: bool


Row = tuple[Span, ...]


@dataclass
class TermFrame:
    duration: float
    rows: list[Row]
    cursor: tuple[int, int] | None


def _snapshot(screen: pyte.Screen) -> list[Row]:
    rows: list[Row] = []
    for y in range(screen.lines):
        line = screen.buffer[y]
        spans: list[Span] = []
        cur_text, cur_key = '', None
        for x in range(screen.columns):
            ch = line[x]
            key = (ch.fg, ch.bold)
            if key != cur_key and cur_text:
                spans.append(Span(cur_text, cur_key[0], cur_key[1]))
                cur_text = ''
            cur_key = key
            cur_text += ch.data
        if cur_text:
            spans.append(Span(cur_text, cur_key[0], cur_key[1]))
        # Drop trailing whitespace in the default colour
        while spans and not spans[-1].text.strip():
            spans.pop()
        if spans:
            last = spans[-1]
            spans[-1] = Span(last.text.rstrip(), last.fg, last.bold)
        rows.append(tuple(spans))
    return rows


class TermRecorder:
    """Replays terminal output into a pyte screen, keeping timed snapshots."""

    def __init__(self) -> None:  # noqa: D107
        self.screen = pyte.Screen(TERM_COLS, TERM_ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.frames: list[TermFrame] = []

    def feed(self, data: bytes) -> None:
        self.stream.feed(data)

    def snap(self, duration: float, cursor: bool = True) -> None:
        rows = _snapshot(self.screen)
        pos = (self.screen.cursor.x, self.screen.cursor.y) if cursor else None
        if (
            self.frames
            and self.frames[-1].rows == rows
            and (self.frames[-1].cursor == pos)
        ):
            self.frames[-1].duration += duration
        else:
            self.frames.append(TermFrame(duration, rows, pos))

    def prompt(self) -> None:
        self.feed(f'\x1b[1;32m{PROMPT}\x1b[0m'.encode())

    def type(self, text: str) -> None:
        for ch in text:
            self.feed(ch.encode())
            self.snap(TYPE_DELAY)

    def run(self, argv: list[str], cwd: Path) -> None:
        """Run argv on a pty, recording the screen as its output arrives."""
        master, slave = pty.openpty()
        fcntl.ioctl(
            slave, termios.TIOCSWINSZ, struct.pack('HHHH', TERM_ROWS, TERM_COLS, 0, 0)
        )
        # The pty does the newline translation a real terminal would.
        env = dict(os.environ, TERM='xterm-256color', COLUMNS=str(TERM_COLS))
        env.pop('NO_COLOR', None)
        proc = subprocess.Popen(
            argv, cwd=cwd, stdin=slave, stdout=slave, stderr=slave, env=env
        )
        os.close(slave)
        last = time.monotonic()
        pending = False
        while True:
            ready, _, _ = select.select([master], [], [], MIN_FRAME)
            now = time.monotonic()
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b''
                if not data:
                    break
                self.feed(data)
                pending = True
            if pending and now - last >= MIN_FRAME:
                # The previous screen was visible until now
                self.frames[-1].duration += min(now - last, MAX_IDLE)
                self.snap(0.0, cursor=False)
                last, pending = now, False
        os.close(master)
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f'{argv[0]} failed with exit code {proc.returncode}')
        self.frames[-1].duration += min(time.monotonic() - last, MAX_IDLE)
        self.snap(0.0, cursor=False)


def record_terminal(workdir: Path, ocrmypdf: list[str]) -> list[TermFrame]:
    rec = TermRecorder()
    rec.prompt()
    rec.snap(0.8)
    for n, line in enumerate(COMMAND_LINES):
        if n:
            rec.feed(b'\r\n> ')
        rec.type(line)
    rec.snap(0.5)
    rec.feed(b'\r\n')
    typed = shlex.split(' '.join(line.removesuffix('\\') for line in COMMAND_LINES))
    argv = [*ocrmypdf, *typed[1:]]
    rec.run(argv, cwd=workdir)
    rec.prompt()
    rec.snap(2.5)
    return rec.frames


# --- The OCR'd page ----------------------------------------------------------

BIDI_MARKS = dict.fromkeys([0x200E, 0x200F, *range(0x202A, 0x202F)])


@dataclass
class Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


def page_words(pdf: Path) -> tuple[float, float, list[Word]]:
    """Return page size and the words of the text layer, in points."""
    xhtml = subprocess.run(
        ['pdftotext', '-bbox-layout', str(pdf), '-'],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    xhtml = xhtml.split('<html', 1)[1]  # drop the DOCTYPE
    root = ET.fromstring('<html' + xhtml)
    ns = {'h': 'http://www.w3.org/1999/xhtml'}
    page = root.find('.//h:page', ns)
    assert page is not None
    words = [
        Word(
            (w.text or '').translate(BIDI_MARKS).strip(),
            *(float(w.attrib[k]) for k in ('xMin', 'yMin', 'xMax', 'yMax')),
        )
        for w in page.iterfind('.//h:word', ns)
    ]
    for w in words:
        # -bbox-layout gives right-to-left words in visual order
        if any(unicodedata.bidirectional(c) in ('R', 'AL') for c in w.text):
            w.text = w.text[::-1]
    return float(page.attrib['width']), float(page.attrib['height']), words


def check_ocr(words: list[Word]) -> None:
    """Fail if Tesseract did not read the greetings correctly."""

    def squash(s: str) -> str:
        return ''.join(unicodedata.normalize('NFKC', s).split())

    got = squash(''.join(w.text for w in words))
    want = squash(''.join(g for g, _ in GREETINGS))
    if got != want:
        raise SystemExit(
            f"OCR result does not match the page.\n  expected: {want}\n"
            f"  got:      {got}\nAdjust SCAN_* or LANGUAGES and try again."
        )


def page_image(pdf: Path, width_px: int) -> str:
    """Render the page as a grayscale JPEG data URI."""
    png = subprocess.run(
        ['pdftoppm', '-png', '-gray', '-singlefile', '-scale-to-x', str(width_px)]
        + ['-scale-to-y', '-1', str(pdf)],
        check=True,
        capture_output=True,
    ).stdout
    im = Image.open(io.BytesIO(png)).convert('L')
    buf = io.BytesIO()
    im.save(buf, format='JPEG', quality=70, optimize=True)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()


# --- The animation -----------------------------------------------------------

W, H = 800, 512
TITLE_H = 36  # window title bar
CAPTION_H = 56  # caption strip along the bottom
BODY_BOTTOM = H - CAPTION_H

MONO = (
    "ui-monospace, 'SF Mono', Menlo, Consolas, 'DejaVu Sans Mono', "
    "'Liberation Mono', monospace"
)
SANS = "system-ui, -apple-system, 'Segoe UI', Roboto, 'Noto Sans', sans-serif"

TERM_FONT = 19.5
TERM_LINE = 26
TERM_PAD = 24
TERM_BG = '#1e1e2e'
TERM_FG = '#cdd6f4'
ANSI = {
    'black': '#45475a',
    'red': '#f38ba8',
    'green': '#a6e3a1',
    'brown': '#f9e2af',  # pyte's name for yellow
    'yellow': '#f9e2af',
    'blue': '#89b4fa',
    'magenta': '#f5c2e7',
    'cyan': '#94e2d5',
    'white': '#bac2de',
}

# The viewer's page area and side panel
PAGE_X, PAGE_Y, PAGE_W = 28, 98, 476
PANEL_X, PANEL_W = 528, 248
SEARCH_X, SEARCH_W = 500, 276

TYPE_SEARCH = 0.14  # seconds per character typed in the search box
SEARCH_TERM = 'Привет'
END_HOLD = 6.0  # final pause before the animation loops

CAPTIONS = {
    'scan': [
        "This scanned PDF is only a picture of a page.",
        "It looks like text, but a computer can't read it.",
    ],
    'scan-search': [
        "Searching finds nothing. There's no text to select or copy either.",
    ],
    'terminal': [
        "OCRmyPDF uses OCR (optical character recognition) to read the",
        "text and add it to the PDF. It runs from the command line.",
    ],
    'ocr': ["The new PDF looks the same, but now it has a hidden text layer..."],
    'ocr-search': ["...so you can search it..."],
    'ocr-select': ["...and select and copy text, in any language."],
}


def fg_color(name: str) -> str:
    if name == 'default':
        return TERM_FG
    if name.startswith('bright'):
        name = name[6:]
    if name in ANSI:
        return ANSI[name]
    if len(name) == 6:
        return '#' + name
    return TERM_FG


@dataclass
class Movie:
    defs: dict[str, str] = field(default_factory=dict)
    frames: list[tuple[float, str]] = field(default_factory=list)

    def define(self, prefix: str, content: str) -> str:
        """Store a reusable element, returning a <use> that shows it."""
        for k, v in self.defs.items():
            if v == content:
                return f'<use href="#{k}"/>'
        key = f'{prefix}{len(self.defs)}'
        self.defs[key] = content
        return f'<use href="#{key}"/>'

    def add(self, duration: float, *parts: str) -> None:
        if self.frames and self.frames[-1][1] == ''.join(parts):
            self.frames[-1] = (self.frames[-1][0] + duration, self.frames[-1][1])
        else:
            self.frames.append((duration, ''.join(parts)))

    def caption(self, key: str) -> str:
        lines = CAPTIONS[key]
        mid = BODY_BOTTOM + CAPTION_H / 2
        top = mid - (len(lines) - 1) * 11
        body = ''.join(
            f'<text x="{W / 2}" y="{top + n * 22 + 6:.1f}" text-anchor="middle" '
            f'class="cap">{escape(line)}</text>'
            for n, line in enumerate(lines)
        )
        return self.define('c', body)

    def render(self) -> str:
        total = sum(d for d, _ in self.frames)
        stops, t = [], 0.0
        for i, (d, _) in enumerate(self.frames):
            stops.append(f'{100 * t / total:.3f}%{{transform:translateY({-i * H}px)}}')
            t += d
        stops.append(f'100%{{transform:translateY({-(len(self.frames) - 1) * H}px)}}')
        style = (
            f'@keyframes play{{{"".join(stops)}}}'
            f'#strip{{animation:play {total:.2f}s steps(1,end) infinite}}'
            f'text{{font-family:{SANS}}}'
            f'.t{{font-family:{MONO};font-size:{TERM_FONT}px;white-space:pre}}'
            '.cap{font-size:16px;fill:#e6e6ef}'
        )
        defs = ''.join(
            content.replace('<g>', f'<g id="{k}">', 1)
            if content.startswith('<g>')
            else f'<g id="{k}">{content}</g>'
            for k, content in self.defs.items()
        )
        strip = ''.join(
            f'<g transform="translate(0 {i * H})">{body}</g>'
            for i, (_, body) in enumerate(self.frames)
        )
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img">'
            '<title>OCRmyPDF demo: a scanned PDF has no text; OCRmyPDF runs on '
            'the command line and adds a searchable, copyable text layer</title>'
            f'<style>{style}</style>'
            f'<defs>{defs}'
            f'<clipPath id="card"><rect width="{W}" height="{H}" rx="12"/></clipPath>'
            '</defs>'
            f'<g clip-path="url(#card)"><g id="strip">{strip}</g></g></svg>\n'
        )


def traffic_lights() -> str:
    return ''.join(
        f'<circle cx="{x}" cy="{TITLE_H / 2}" r="6" fill="{c}"/>'
        for x, c in ((20, '#ff5f58'), (40, '#ffbd2e'), (60, '#18c132'))
    )


def caption_strip() -> str:
    return f'<rect y="{BODY_BOTTOM}" width="{W}" height="{CAPTION_H}" fill="#11111b"/>'


def terminal_scene(movie: Movie, frames: list[TermFrame]) -> None:
    chrome = movie.define(
        'term',
        f'<rect width="{W}" height="{H}" fill="{TERM_BG}"/>'
        f'<rect width="{W}" height="{TITLE_H}" fill="#181825"/>'
        + traffic_lights()
        + f'<text x="{W / 2}" y="{TITLE_H / 2 + 5}" text-anchor="middle" '
        'font-size="14" fill="#a6adc8">Terminal</text>' + caption_strip(),
    )
    caption = movie.caption('terminal')
    char_w = TERM_FONT * 0.6
    top = TITLE_H + 14
    for frame in frames:
        if frame.duration < 0.01:
            continue
        parts = [chrome, caption]
        for y, row in enumerate(frame.rows):
            if not row:
                continue
            tspans = ''.join(
                f'<tspan fill="{fg_color(s.fg)}"'
                + (' font-weight="bold"' if s.bold else '')
                + f'>{escape(s.text)}</tspan>'
                for s in row
            )
            use = movie.define(
                'r', f'<text class="t" x="{TERM_PAD}" y="0">{tspans}</text>'
            )
            parts.append(
                use.replace('/>', f' y="{top + (y + 0.78) * TERM_LINE:.1f}"/>')
            )
        if frame.cursor:
            cx, cy = frame.cursor
            parts.append(
                f'<rect x="{TERM_PAD + cx * char_w:.1f}" '
                f'y="{top + cy * TERM_LINE + 3:.1f}" '
                f'width="{char_w:.1f}" height="{TERM_LINE - 4}" fill="{TERM_FG}" '
                'opacity="0.8"/>'
            )
        movie.add(frame.duration, *parts)


class Viewer:
    """A minimal PDF viewer window drawn around the page image."""

    def __init__(  # noqa: D107
        self, movie: Movie, image: str, page_size: tuple[float, float]
    ):
        self.movie = movie
        self.scale = PAGE_W / page_size[0]
        self.page_h = page_size[1] * self.scale
        movie.defs['page'] = (
            f'<image href="{image}" width="{PAGE_W}" height="{self.page_h:.1f}"/>'
        )

    def chrome(self, filename: str) -> str:
        sx, sy = SEARCH_X, TITLE_H + 9
        return self.movie.define(
            'v',
            f'<rect width="{W}" height="{H}" fill="#f4f4f6"/>'
            f'<rect width="{W}" height="{TITLE_H}" fill="#e2e2e7"/>'
            + traffic_lights()
            + f'<text x="{W / 2}" y="{TITLE_H / 2 + 5}" text-anchor="middle" '
            f'font-size="14" fill="#333">{escape(filename)}</text>'
            f'<line x1="0" x2="{W}" y1="{TITLE_H + 40.5}" y2="{TITLE_H + 40.5}" '
            'stroke="#d0d0d6"/>'
            f'<text x="24" y="{TITLE_H + 26}" font-size="13" fill="#555">'
            'Page 1 of 1     100%</text>'
            f'<rect x="{sx}" y="{sy}" width="{SEARCH_W}" height="24" rx="12" '
            'fill="#fff" stroke="#c4c4cc"/>'
            f'<circle cx="{sx + 16}" cy="{sy + 11}" r="5" fill="none" '
            'stroke="#888" stroke-width="1.6"/>'
            f'<line x1="{sx + 19.5}" y1="{sy + 14.5}" x2="{sx + 23}" y2="{sy + 18}" '
            'stroke="#888" stroke-width="1.8" stroke-linecap="round"/>'
            f'<rect y="{TITLE_H + 41}" width="{W}" '
            f'height="{BODY_BOTTOM - TITLE_H - 41}" '
            'fill="#5f646c"/>'
            f'<rect x="{PAGE_X + 3}" y="{PAGE_Y + 4}" width="{PAGE_W}" '
            f'height="{self.page_h:.1f}" fill="#000" opacity="0.35"/>'
            f'<use href="#page" x="{PAGE_X}" y="{PAGE_Y}"/>' + caption_strip(),
        )

    def search(self, text: str, result: str = '', found: bool = True) -> str:
        sy = TITLE_H + 9
        out = (
            f'<text x="{SEARCH_X + 32}" y="{sy + 17}" font-size="14" fill="#222">'
            f'{escape(text)}</text>'
        )
        if result:
            color = '#666' if found else '#c62828'
            out += (
                f'<text x="{SEARCH_X + SEARCH_W - 14}" y="{sy + 17}" font-size="12" '
                f'text-anchor="end" fill="{color}">{escape(result)}</text>'
            )
        return out

    def box(self, w: Word, color: str, opacity: float, frac=(0.0, 1.0)) -> str:
        x0 = w.x0 + (w.x1 - w.x0) * frac[0]
        x1 = w.x0 + (w.x1 - w.x0) * frac[1]
        s = self.scale
        return (
            f'<rect x="{PAGE_X + x0 * s - 2:.1f}" y="{PAGE_Y + w.y0 * s - 2:.1f}" '
            f'width="{(x1 - x0) * s + 4:.1f}" height="{(w.y1 - w.y0) * s + 4:.1f}" '
            f'fill="{color}" opacity="{opacity}"/>'
        )

    def panel(self, lines: list[str]) -> str:
        top, bottom = PAGE_Y, PAGE_Y + self.page_h
        body = (
            f'<rect x="{PANEL_X}" y="{top}" width="{PANEL_W}" '
            f'height="{bottom - top:.1f}" rx="8" fill="#fff"/>'
            f'<text x="{PANEL_X + 18}" y="{top + 28}" font-size="13" '
            'font-weight="bold" fill="#555">Copied text</text>'
            f'<line x1="{PANEL_X + 18}" x2="{PANEL_X + PANEL_W - 18}" '
            f'y1="{top + 40.5}" y2="{top + 40.5}" stroke="#e0e0e6"/>'
        )
        step = min(22.0, (bottom - top - 60) / max(len(lines), 1))
        for n, line in enumerate(lines):
            body += (
                f'<text x="{PANEL_X + 18}" y="{top + 62 + n * step:.1f}" '
                f'font-size="16" fill="#1a1a1a">{escape(line)}</text>'
            )
        return self.movie.define('p', body)


def text_lines(words: list[Word]) -> list[str]:
    """Group words into lines as a copy/paste of the page would."""
    lines: list[list[Word]] = []
    for w in sorted(words, key=lambda w: (round(w.y0 / 20), w.x0)):
        if (
            lines
            and abs(lines[-1][-1].y0 - w.y0) < 10
            and (w.x0 - lines[-1][-1].x1 < 20)
        ):
            lines[-1].append(w)
        else:
            lines.append([w])
    order = {id(w): i for i, w in enumerate(words)}
    lines.sort(key=lambda ln: order[id(ln[0])])
    return [' '.join(w.text for w in ln) for ln in lines]


def viewer_scenes(
    movie: Movie,
    viewer: Viewer,
    words: list[Word],
    terminal: list[TermFrame],
) -> None:
    before = viewer.chrome(INPUT_NAME)
    movie.add(2.4, before, movie.caption('scan'))
    for n in range(1, 6):
        movie.add(
            TYPE_SEARCH, before, movie.caption('scan'), viewer.search('Hello'[:n])
        )
    movie.add(0.4, before, movie.caption('scan'), viewer.search('Hello'))
    movie.add(
        3.0,
        before,
        movie.caption('scan-search'),
        viewer.search('Hello', 'No matches', found=False),
    )

    terminal_scene(movie, terminal)

    after = viewer.chrome(OUTPUT_NAME)
    movie.add(2.4, after, movie.caption('ocr'))
    for n in range(1, len(SEARCH_TERM) + 1):
        movie.add(
            TYPE_SEARCH, after, movie.caption('ocr'), viewer.search(SEARCH_TERM[:n])
        )
    hit = next(w for w in words if SEARCH_TERM in w.text)
    search = viewer.search(SEARCH_TERM, '1 of 1')
    highlight = viewer.box(hit, '#ffcc00', 0.55, search_span(hit.text))
    movie.add(2.4, after, movie.caption('ocr-search'), search, highlight)

    selected = ''
    for w in words:
        selected += viewer.box(w, '#2f7cf6', 0.35)
        movie.add(0.07, after, movie.caption('ocr-select'), search, selected)
    movie.add(0.8, after, movie.caption('ocr-select'), search, selected)
    movie.add(
        END_HOLD,
        after,
        movie.caption('ocr-select'),
        search,
        selected,
        viewer.panel(text_lines(words)),
    )


def search_span(word: str) -> tuple[float, float]:
    """Locate SEARCH_TERM within word, as fractions of the word's width."""
    family = next(f for g, f in GREETINGS if SEARCH_TERM in g)
    path = subprocess.run(
        ['fc-match', '-f', '%{file}', family],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    font = ImageFont.truetype(path, 100)
    before = word[: word.index(SEARCH_TERM)]
    total = font.getlength(word)
    start = font.getlength(before)
    return start / total, (start + font.getlength(SEARCH_TERM)) / total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', type=Path, default=HERE / 'demo.svg')
    parser.add_argument(
        '--workdir', type=Path, help="keep intermediate files here (default: temp)"
    )
    parser.add_argument(
        '--ocrmypdf',
        default='ocrmypdf',
        help="command used to run ocrmypdf (default: %(default)s)",
    )
    parser.add_argument('--dump-terminal', action='store_true')
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        workdir = args.workdir or Path(tmp)
        workdir.mkdir(parents=True, exist_ok=True)
        make_scan(workdir)
        frames = record_terminal(workdir, shlex.split(args.ocrmypdf))
        if args.dump_terminal:
            for f in frames:
                print(f'--- {f.duration:.2f}s')
                for row in f.rows:
                    print(''.join(s.text for s in row))
        output_pdf = workdir / OUTPUT_NAME
        page_w, page_h, words = page_words(output_pdf)
        check_ocr(words)
        movie = Movie()
        viewer = Viewer(movie, page_image(output_pdf, PAGE_W * 2), (page_w, page_h))
        viewer_scenes(movie, viewer, words, frames)
    args.output.write_text(movie.render(), encoding='utf-8')
    total = sum(d for d, _ in movie.frames)
    print(
        f"Wrote {args.output} ({args.output.stat().st_size // 1024} KiB, "
        f"{len(movie.frames)} frames, {total:.1f} s)"
    )


if __name__ == '__main__':
    main()
