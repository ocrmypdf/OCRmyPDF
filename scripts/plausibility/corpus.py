# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Labelled data for calibrating and evaluating text plausibility.

Genuine text comes from the translated message catalogs (.mo) installed on the
system, which cover many languages and scripts. Damaged text is made from it by
the kinds of corruption seen in real PDFs. OCR output comes from running
Tesseract on rendered text (genuine) and on photographs (garbage).

Catalog files are split into train and test halves by a hash of their path,
so calibration and evaluation never share a source.
"""

from __future__ import annotations

import gettext
import hashlib
import random
import re
import subprocess
import unicodedata
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

LOCALES = {
    'en': 'eng',
    'fr': 'fra',
    'de': 'deu',
    'es': 'spa',
    'pt_BR': 'por',
    'ru': 'rus',
    'el': 'ell',
    'ar': 'ara',
    'hi': 'hin',
    'zh_CN': 'chi_sim',
    'ja': 'jpn',
    'ko': 'kor',
}

FONTS = {
    'default': '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    'serif': '/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf',
    'ara': '/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf',
    'hin': '/usr/share/fonts/truetype/noto/NotoSerifDevanagari-Regular.ttf',
    'cjk': '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
}
CJK_FONT_INDEX = {'jpn': 0, 'kor': 1, 'chi_sim': 2}

_FORMAT = re.compile(
    r'%(?:\d+\$)?[-+ #0]*\d*(?:\.\d+)?[hlLqjzt]*[diouxXeEfFgGcsp%]'
    r'|\{[^{}]*\}|<[^<>]*>|\$\{?\w+\}?|&\w+;|\\[nt]'
)
_MNEMONIC = re.compile(r'(?<=\w)_(?=\w)|^_|&(?=\w)|\(_\w\)')


def _clean(s: str) -> str:
    s = _FORMAT.sub(' ', s)
    s = _MNEMONIC.sub('', s)
    return ' '.join(s.split())


def split_of(path: Path) -> str:
    """'train' or 'test', decided by the catalog's file name."""
    h = hashlib.sha1(path.name.encode()).digest()[0]
    return 'train' if h % 2 == 0 else 'test'


def catalog_strings(locale: str, split: str) -> list[str]:
    """Cleaned translated strings for a locale; English comes from msgids."""
    src = 'fr' if locale == 'en' else locale
    out: list[str] = []
    for mo in sorted(Path('/usr/share/locale', src, 'LC_MESSAGES').glob('*.mo')):
        if split_of(mo) != split:
            continue
        try:
            with mo.open('rb') as f:
                catalog = gettext.GNUTranslations(f)._catalog
        except Exception:
            continue
        for k, v in catalog.items():
            if not k:
                continue  # header
            text = k[0] if isinstance(k, tuple) else k
            if locale != 'en':
                text = v
            text = _clean(text)
            if (
                len(text) >= 12
                and len(text.split()) >= 2
                or (locale in ('zh_CN', 'ja', 'ko') and len(text) >= 6)
            ):
                out.append(text)
    # Catalogs repeat common strings; keep one of each
    return list(dict.fromkeys(out))


def documents(
    locale: str, split: str, lines: int = 30, seed: int = 0
) -> list[list[str]]:
    """Shuffled catalog strings grouped into documents of ``lines`` lines."""
    strings = catalog_strings(locale, split)
    random.Random(f'{seed}{locale}{split}').shuffle(strings)
    return [strings[i : i + lines] for i in range(0, len(strings) - lines + 1, lines)]


# --- numbers ---------------------------------------------------------------


def numeric_document(rng: random.Random, lines: int = 30) -> list[str]:
    """Rows of a ledger or table: dates, amounts, codes, percentages."""
    out = []
    for _ in range(lines):
        d, m, y = rng.randint(1, 28), rng.randint(1, 12), rng.randint(1990, 2030)
        date = rng.choice(
            [f'{d:02d}/{m:02d}/{y}', f'{y}-{m:02d}-{d:02d}', f'{d}.{m}.{y}']
        )
        amount = rng.uniform(0, 99999)
        money = rng.choice(
            [f'${amount:,.2f}', f'{amount:,.2f}', f'€{amount:.2f}', f'{amount:.0f}']
        )
        code = rng.choice(
            [
                f'INV-{rng.randint(1000, 99999)}',
                f'A{rng.randint(1, 99)}',
                f'#{rng.randint(1, 9999)}',
            ]
        )
        pct = f'{rng.uniform(0, 100):.1f}%'
        qty = str(rng.randint(1, 500))
        row = [date, code, qty, money, pct]
        rng.shuffle(row)
        out.append(' '.join(row[: rng.randint(3, 5)]))
    return out


# --- damage ----------------------------------------------------------------

Damage = Callable[[list[str], random.Random], list[str]]


def _letters(lines: list[str]) -> list[str]:
    return sorted({c for line in lines for c in line if c.isalpha()})


def _translate(lines: list[str], table: dict[int, str]) -> list[str]:
    return [line.translate(table) for line in lines]


def cipher(lines, rng):
    """A consistent permutation of the letters used: a broken ToUnicode map."""
    letters = _letters(lines)
    shuffled = letters[:]
    rng.shuffle(shuffled)
    return _translate(
        lines, {ord(a): b for a, b in zip(letters, shuffled, strict=True)}
    )


def shift(lines, rng):
    """Every character offset by a constant: a font's codes taken as Unicode."""
    k = rng.choice([-29, -3, 3, 29, 31, rng.randint(-60, 60) or 7])
    table = {}
    for line in lines:
        for c in line:
            if not c.isspace():
                table[ord(c)] = chr(max(33, ord(c) + k))
    return _translate(lines, table)


def ascii_soup(lines, rng):
    """Glyph ids read as ASCII, like a font with an identity ToUnicode map."""
    offset = rng.randint(0, 93)
    table = {}
    for line in lines:
        for c in line:
            if not c.isspace():
                table[ord(c)] = chr(33 + (ord(c) * 7 + offset) % 94)
    return _translate(lines, table)


def random_letters(lines, rng):
    """Each letter replaced by a random letter of the same alphabet."""
    letters = _letters(lines) or ['x']
    return [
        ''.join(rng.choice(letters) if c.isalpha() else c for c in line)
        for line in lines
    ]


def private_use(lines, rng):
    """Characters mapped into the Private Use Area."""
    base = 0xE000 + rng.randint(0, 2000)
    return [
        ''.join(
            c if c.isspace() or c.isdigit() else chr(base + ord(c) % 4000) for c in line
        )
        for line in lines
    ]


def mojibake(lines, rng):
    """UTF-8 decoded as Windows-1252."""
    return [line.encode('utf-8').decode('cp1252', errors='replace') for line in lines]


# Characters OCR confuses, both ways round
CONFUSIONS = [
    ('l', '1'),
    ('I', 'l'),
    ('rn', 'm'),
    ('m', 'rn'),
    ('e', 'c'),
    ('c', 'e'),
    ('h', 'b'),
    ('o', '0'),
    ('O', '0'),
    ('i', 'l'),
    ('a', 'o'),
    ('u', 'n'),
    ('n', 'u'),
    ('S', '5'),
    ('B', '8'),
    ('cl', 'd'),
    ('d', 'cl'),
    ('f', 't'),
    ('t', 'f'),
    ('v', 'y'),
    ('é', 'e'),
    ('ü', 'u'),
]


def _misread_word(word: str, rng: random.Random, alphabet: list[str]) -> str:
    options = [(a, b) for a, b in CONFUSIONS if a in word]
    if options:
        a, b = rng.choice(options)
        i = rng.choice([i for i in range(len(word)) if word.startswith(a, i)])
        return word[:i] + b + word[i + len(a) :]
    letters = [i for i, c in enumerate(word) if c.isalpha()]
    if not letters:
        return word
    i = rng.choice(letters)
    # Another letter of the document's own script, as OCR would misread it
    script = unicodedata.name(word[i], '').split(' ')[0]
    same = [c for c in alphabet if unicodedata.name(c, '').startswith(script)]
    return word[:i] + rng.choice(same or alphabet) + word[i + 1 :]


def misread(lines: list[str], rng: random.Random, rate: float) -> list[str]:
    """OCR misreads, which leave every line text.

    Each word with letters, at the given rate, gets one confusable character
    substituted.
    """
    alphabet = _letters(lines) or ['x']
    out = []
    for line in lines:
        words = line.split(' ')
        out.append(
            ' '.join(
                _misread_word(w, rng, alphabet)
                if any(c.isalpha() for c in w) and rng.random() < rate
                else w
                for w in words
            )
        )
    return out


DAMAGES: dict[str, Damage] = {
    'cipher': cipher,
    'shift': shift,
    'ascii_soup': ascii_soup,
    'random_letters': random_letters,
    'private_use': private_use,
    'mojibake': mojibake,
}


# --- OCR -------------------------------------------------------------------

PHOTOS = sorted(
    p
    for p in Path('/usr/share/backgrounds').rglob('*')
    if p.suffix.lower() in ('.jpg', '.png')
)


@dataclass
class OcrJob:
    """A page image to OCR, with the lines rendered on it."""

    name: str
    lang: str
    image: Path
    hocr: Path
    label: str  # 'text' or 'garbage'
    lines: list[str] = field(default_factory=list)


def render_page(
    lines: list[str], lang: str, out: Path, rng: random.Random, severity: int = 0
) -> None:
    """Render text as a degraded scan; a higher severity degrades it more."""
    from PIL import Image, ImageDraw, ImageFont

    if lang in CJK_FONT_INDEX:
        font_path, index = FONTS['cjk'], CJK_FONT_INDEX[lang]
    else:
        font_path = FONTS.get(lang) or rng.choice([FONTS['default'], FONTS['serif']])
        index = 0
    size = rng.choice([22, 26, 30, 36])
    font = ImageFont.truetype(font_path, size, index=index)
    img = Image.new('L', (1700, 2200), 255)
    draw = ImageDraw.Draw(img)
    direction = 'rtl' if lang == 'ara' else None
    y = 100
    for line in lines:
        draw.text(
            (100 if direction is None else 1600, y),
            line[:70],
            fill=0,
            font=font,
            direction=direction,
            anchor='la' if direction is None else 'ra',
        )
        y += int(size * 1.6)
        if y > 2100:
            break
    _degrade(img, rng, severity).save(out)


def _degrade(img, rng: random.Random, severity: int):
    """Scan an image: mildly at severity 0, as a poor scan at 1 to 3."""
    from PIL import Image, ImageFilter

    if severity == 0:
        if rng.random() < 0.7:
            img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.3, 1.2)))
        if rng.random() < 0.5:
            small = img.resize((850, 1100))
            img = small.resize((1700, 2200))
        noise = Image.effect_noise(img.size, rng.uniform(5, 30))
        img = Image.blend(img, noise, 0.15)
    else:
        # A poor scan: low resolution, blur, noise, then thresholded
        scale = (0.5, 0.4, 0.33)[min(severity, 3) - 1]
        img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.8, 1.2) * severity))
        small = img.resize((int(1700 * scale), int(2200 * scale)))
        img = small.resize((1700, 2200))
        noise = Image.effect_noise(img.size, 20 + 15 * severity)
        img = Image.blend(img, noise, 0.2)
        cut = rng.randint(150, 200)
        img = img.point(lambda v: 255 if v > cut else 0)
    return img


def table_rows(prose: list[str], rng: random.Random) -> list[list[str]]:
    """A header of words, then rows of a ledger, as cells."""
    words = [w for line in prose for w in line.split() if w.isalpha()] or ['Total']
    rows = [line.split() for line in numeric_document(rng, rng.randint(10, 20))]
    width = min(len(r) for r in rows)
    rows = [r[:width] for r in rows]
    header = [rng.choice(words)[:12] for _ in range(width)]
    return [header, *rows]


def render_table_page(
    prose: list[str],
    rows: list[list[str]],
    lang: str,
    out: Path,
    rng: random.Random,
    severity: int = 0,
) -> list[str]:
    """Render prose around a ruled table, as a scan; return the lines drawn.

    Rules, boxes and margin bars are what turn into stray marks in OCR.
    """
    from PIL import Image, ImageDraw, ImageFont

    font_path = FONTS.get(lang) or rng.choice([FONTS['default'], FONTS['serif']])
    size = rng.choice([22, 26, 30])
    font = ImageFont.truetype(font_path, size)
    img = Image.new('L', (1700, 2200), 255)
    draw = ImageDraw.Draw(img)
    rule = rng.randint(1, 4)
    pad = int(size * rng.uniform(0.3, 0.8))
    pitch = int(size * 1.6)
    drawn: list[str] = []
    y = 150
    before = rng.randint(2, 6)
    for line in prose[:before]:
        draw.text((150, y), line[:60], fill=0, font=font)
        drawn.append(line[:60])
        y += pitch
    y += pitch
    col_w = [
        int(max(font.getlength(r[c]) for r in rows)) + 2 * pad
        for c in range(len(rows[0]))
    ]
    xs = [150]
    for w in col_w:
        xs.append(xs[-1] + w)
    style = rng.choice(['grid', 'rows', 'box', 'header'])
    top = y
    row_h = size + 2 * pad
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            draw.text((xs[c] + pad, y + pad), cell, fill=0, font=font)
        drawn.append(' '.join(row))
        if style in ('grid', 'rows') or (style == 'header' and r == 0):
            draw.line([(xs[0], y + row_h), (xs[-1], y + row_h)], fill=0, width=rule)
        y += row_h
        if y > 1900:
            break
    if style in ('grid', 'box', 'rows'):
        draw.rectangle([xs[0], top, xs[-1], y], outline=0, width=rule)
    if style == 'grid':
        for x in xs[1:-1]:
            draw.line([(x, top), (x, y)], fill=0, width=rule)
    y += pitch
    for line in prose[before:]:
        if y > 2050:
            break
        draw.text((150, y), line[:60], fill=0, font=font)
        drawn.append(line[:60])
        y += pitch
    if rng.random() < 0.4:  # page border
        draw.rectangle([80, 80, 1620, 2120], outline=0, width=rng.randint(1, 5))
    if rng.random() < 0.3:  # change bar in the margin
        y0 = rng.randint(150, 1500)
        draw.line([(110, y0), (110, y0 + rng.randint(100, 500))], fill=0, width=4)
    _degrade(img, rng, severity).save(out)
    return drawn


def _line_art(out: Path, rng: random.Random) -> None:
    """Charts, diagrams, rules and borders: the non-text a scanner sees."""
    from PIL import Image, ImageDraw

    img = Image.new('L', (1700, 2200), 255)
    draw = ImageDraw.Draw(img)
    for _ in range(rng.randint(20, 200)):
        kind = rng.random()
        x0, y0 = rng.randint(0, 1700), rng.randint(0, 2200)
        x1, y1 = x0 + rng.randint(-400, 400), y0 + rng.randint(-400, 400)
        width = rng.randint(1, 6)
        if kind < 0.5:
            draw.line([(x0, y0), (x1, y1)], fill=0, width=width)
        elif kind < 0.8:
            box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            draw.ellipse(box, outline=0, width=width)
        else:
            r = rng.randint(2, 12)
            draw.rectangle([x0, y0, x0 + r, y0 + r], fill=0)
    if rng.random() < 0.5:  # dark scanner border
        edge = rng.randint(20, 120)
        draw.rectangle([0, 0, edge, 2200], fill=rng.randint(0, 60))
    noise = Image.effect_noise(img.size, rng.uniform(10, 60))
    Image.blend(img, noise, 0.2).save(out)


def garbage_images(
    workdir: Path, split: str, text_pages: list[OcrJob]
) -> Iterator[tuple[Path, str]]:
    """Images that yield OCR garbage, with the language to OCR them in."""
    from PIL import Image, ImageOps

    rng = random.Random(f'garbage{split}')
    langs = ('eng', 'fra', 'chi_sim') if split == 'train' else ('eng', 'deu', 'rus')
    photos = [p for i, p in enumerate(PHOTOS) if (i % 2 == 0) == (split == 'train')]
    for photo in photos:
        yield photo, rng.choice(langs)
        dithered = workdir / f'{split}-dither-{photo.stem}.png'
        if not dithered.exists():
            im = Image.open(photo).convert('L')
            im.thumbnail((1700, 2200))
            im.convert('1').save(dithered)  # Floyd-Steinberg
        yield dithered, rng.choice(langs)
    for i in range(30):
        art = workdir / f'{split}-art-{i}.png'
        if not art.exists():
            _line_art(art, rng)
        yield art, rng.choice(langs)
    for job in text_pages[::2]:
        # Text OCR'd sideways or mirrored (bleed-through) reads as garbage
        sideways = workdir / f'{split}-sideways-{job.image.stem}.png'
        mirrored = workdir / f'{split}-mirror-{job.image.stem}.png'
        if not sideways.exists():
            im = Image.open(job.image)
            im.rotate(90, expand=True).save(sideways)
            ImageOps.mirror(im).save(mirrored)
        yield sideways, job.lang
        yield mirrored, job.lang


def _run_tesseract(job: OcrJob) -> OcrJob:
    if not job.hocr.exists():
        subprocess.run(
            ['tesseract', job.image, job.hocr.with_suffix(''), '-l', job.lang, 'hocr'],
            capture_output=True,
            check=False,
            env={
                'OMP_THREAD_LIMIT': '1',
                'PATH': '/home/linuxbrew/.linuxbrew/bin:/usr/bin',
            },
        )
    return job


ENGINES = ('tesseract', 'rapidocr')


def _ocr_runner(engine: str) -> Callable[[OcrJob], OcrJob]:
    if engine == 'tesseract':
        return _run_tesseract
    if engine == 'rapidocr':
        import rapidocr_run

        return rapidocr_run.run_rapidocr
    raise ValueError(f"unknown OCR engine {engine!r}")


def _hocr_path(path: Path, engine: str) -> Path:
    """Where an engine's hOCR goes: Tesseract's beside the images.

    Other engines' go in a sibling directory named for the engine, so that
    every engine reads the same images.
    """
    if engine == 'tesseract':
        return path
    return path.parent.with_name(f'{path.parent.name}_{engine}') / path.name


def _run_jobs(jobs: list[OcrJob], engine: str) -> list[OcrJob]:
    """OCR the jobs not yet OCR'd, in parallel; keep those with hOCR."""
    todo = [j for j in jobs if not j.hocr.exists()]
    if todo:
        # RapidOCR's engines use far more memory than Tesseract
        workers = None if engine == 'tesseract' else 16
        with ProcessPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_ocr_runner(engine), todo))
    return [j for j in jobs if j.hocr.exists()]


def build_ocr(
    workdir: Path, split: str, pages_per_lang: int = 4, engine: str = 'tesseract'
) -> list[OcrJob]:
    """Render, degrade and OCR text pages, and OCR photographs."""
    workdir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(f'ocr{split}')
    jobs: list[OcrJob] = []
    for locale, lang in LOCALES.items():
        docs = documents(locale, split, lines=30)
        for i, doc in enumerate(docs[:pages_per_lang]):
            image = workdir / f'{split}-{lang}-{i}.png'
            if not image.exists():
                render_page(doc, lang, image, rng)
            hocr = _hocr_path(image.with_suffix('.hocr'), engine)
            jobs.append(OcrJob(f'{lang}-{i}', lang, image, hocr, 'text', doc))
    text_pages = [j for j in jobs if j.label == 'text']
    for image, lang in garbage_images(workdir, split, text_pages):
        hocr = _hocr_path(workdir / f'{split}-{image.stem}-{lang}.hocr', engine)
        jobs.append(OcrJob(image.stem, lang, image, hocr, 'garbage'))
    return _run_jobs(jobs, engine)


def build_degraded_ocr(
    workdir: Path,
    split: str,
    pages_per_lang: int,
    severities=(1, 2, 3),
    engine: str = 'tesseract',
) -> list[OcrJob]:
    """Text pages rendered as poor scans and OCR'd, for word accuracy truth."""
    workdir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(f'degraded{split}')
    jobs: list[OcrJob] = []
    for locale, lang in LOCALES.items():
        docs = documents(locale, split, lines=30)
        for i, doc in enumerate(docs[:pages_per_lang]):
            for sev in severities:
                image = workdir / f'{split}-{lang}-{i}-s{sev}.png'
                if not image.exists():
                    render_page(doc, lang, image, rng, severity=sev)
                name = f'{lang}-{i}-s{sev}'
                hocr = _hocr_path(image.with_suffix('.hocr'), engine)
                jobs.append(OcrJob(name, lang, image, hocr, 'text', doc))
    return _run_jobs(jobs, engine)


TABLE_LANGS = ('eng', 'fra', 'deu', 'spa', 'rus')


def build_table_ocr(
    workdir: Path,
    split: str,
    pages_per_lang: int,
    severities=(0, 1, 2, 3),
    engine: str = 'tesseract',
) -> list[OcrJob]:
    """Ruled tables of figures among prose, scanned and OCR'd."""
    workdir.mkdir(parents=True, exist_ok=True)
    jobs: list[OcrJob] = []
    for locale, lang in LOCALES.items():
        if lang not in TABLE_LANGS:
            continue
        docs = documents(locale, split, lines=12, seed=1)
        for i, prose in enumerate(docs[:pages_per_lang]):
            for sev in severities:
                rng = random.Random(f'table{split}{lang}{i}{sev}')
                image = workdir / f'{split}-{lang}-{i}-t{sev}.png'
                drawn = render_table_page(
                    prose, table_rows(prose, rng), lang, image, rng, sev
                )
                name = f'{lang}-{i}-t{sev}'
                hocr = _hocr_path(image.with_suffix('.hocr'), engine)
                jobs.append(OcrJob(name, lang, image, hocr, 'text', drawn))
    return _run_jobs(jobs, engine)


def iter_ocr_pages(jobs: list[OcrJob]) -> Iterator[tuple[OcrJob, object]]:
    """Yield each job with its parsed hOCR page, skipping pages that fail to parse."""
    from ocrmypdf.hocrtransform import HocrParser

    for job in jobs:
        try:
            yield job, HocrParser(job.hocr).parse()
        except Exception:
            continue
