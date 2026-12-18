# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Validate word accuracy estimates on the ISRI/UNLV OCR test pages.

The pages are 1990s office documents scanned at 300 dpi, with the text of
each zoned region transcribed. The data may not be redistributed; it is for
validation only, never for fitting. Download the ``*.3B.tar.gz`` sets from
the isri-ocr-evaluation-tools-alt project on SourceForge, unpack them into
one directory, then run from the repository root:

    uv run python misc/plausibility/isri.py DATA_DIR WORK_DIR
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from ocrmypdf._plausibility._scorer import (  # noqa: E402
    LINE_CLASSES,
    Scorer,
    judges_misread,
    line_tokens,
)
from ocrmypdf._plausibility._signals import tokenize  # noqa: E402
from ocrmypdf.hocrtransform import HocrParser  # noqa: E402

LANGS = {'spn': 'spa'}  # sets not in English


# The transcriptions use plain quotes and hyphens; Tesseract prefers typographic
_PLAIN = str.maketrans(
    {
        '\u2018': "'",
        '\u2019': "'",
        '\u201c': '"',
        '\u201d': '"',
        '\u2013': '-',
        '\u2014': '-',
    }
)


def _norm(s: str) -> str:
    return unicodedata.normalize('NFKC', s).translate(_PLAIN)


def _ocr(job: tuple[Path, Path, str]) -> Path:
    image, hocr, lang = job
    if not hocr.exists():
        hocr.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ['tesseract', image, hocr.with_suffix(''), '-l', lang, 'hocr'],
            capture_output=True,
            check=False,
            env={
                'OMP_THREAD_LIMIT': '1',
                'PATH': '/home/linuxbrew/.linuxbrew/bin:/usr/bin',
            },
        )
    return hocr


def _zones(uzn: Path) -> list[tuple[float, float, float, float]]:
    zones = []
    for row in uzn.read_text(errors='replace').splitlines():
        parts = row.split()
        if len(parts) >= 4:
            x, y, w, h = (float(p) for p in parts[:4])
            zones.append((x, y, x + w, y + h))
    return zones


def _zoned_lines(hocr: Path, zones):
    """OCR lines whose centre lies in a zone, in zone order."""
    page = HocrParser(hocr).parse()
    keyed = []
    for i, line in enumerate(page.iter_by_class(*LINE_CLASSES)):
        b = line.bbox
        if b is None:
            continue
        cx, cy = (b.left + b.right) / 2, (b.top + b.bottom) / 2
        for z, (x0, y0, x1, y1) in enumerate(zones):
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                keyed.append((z, i, line))
                break
    return [line for _, _, line in sorted(keyed, key=lambda k: k[:2])]


def _correct_words(truth: list[str], ocr: list[str]) -> list[bool]:
    """Which OCR words match the transcription.

    Words are aligned in order first. Tables and columns may be transcribed
    in another order than OCR reads them, so a word left over is also correct
    if the transcription has an unmatched copy of it.
    """
    matcher = SequenceMatcher(None, truth, ocr, autojunk=False)
    correct = [False] * len(ocr)
    matched_truth = [False] * len(truth)
    for block in matcher.get_matching_blocks():
        correct[block.b : block.b + block.size] = [True] * block.size
        matched_truth[block.a : block.a + block.size] = [True] * block.size
    spare = Counter(w for w, m in zip(truth, matched_truth, strict=True) if not m)
    for i, word in enumerate(ocr):
        if not correct[i] and spare[word] > 0:
            spare[word] -= 1
            correct[i] = True
    return correct


def evaluate_page(scorer: Scorer, hocr: Path, truth_txt: Path, uzn: Path):
    lines = [list(tokenize(line_tokens(ln))) for ln in _zoned_lines(hocr, _zones(uzn))]
    ocr = [t for line in lines for t in line]
    if len(ocr) < 20:
        return None
    text = truth_txt.read_text(encoding='latin-1')  # ISO 8859-1
    truth = [_norm(t.text) for row in text.splitlines() for t in tokenize(row)]
    words = [_norm(t.text) for t in ocr]
    correct = _correct_words(truth, words)
    words = [ok for t, ok in zip(ocr, correct, strict=True) if judges_misread(t)]
    ev = scorer.empty()
    for line in lines:
        ev = ev + scorer.evidence(line)
    acc = ev.accuracy()
    return {
        'true_all': sum(correct) / len(correct),
        'true_words': sum(words) / max(1, len(words)),
        'est': acc.mean,
        'low': acc.low,
        'high': acc.high,
        'theta_est': ev.rule().mean * acc.mean,
        'tokens': len(ocr),
    }


def _stats(pairs: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    n = len(pairs)
    mt = sum(t for t, _ in pairs) / n
    me = sum(e for _, e in pairs) / n
    err = sum(abs(e - t) for t, e in pairs) / n
    vt = sum((t - mt) ** 2 for t, _ in pairs)
    ve = sum((e - me) ** 2 for _, e in pairs)
    cov = sum((t - mt) * (e - me) for t, e in pairs)
    return mt, me, err, cov / ((vt * ve) ** 0.5 or 1.0)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('data', type=Path)
    parser.add_argument('work', type=Path)
    parser.add_argument('--per-set', type=int, default=60)
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()

    jobs, pages = [], []
    for set_dir in sorted(args.data.glob('*.3B')):
        name = set_dir.name.split('.')[0]
        lang = LANGS.get(name, 'eng')
        images = sorted(set_dir.rglob('*.tif'))
        step = max(1, len(images) // args.per_set)
        for image in images[::step][: args.per_set]:
            hocr = args.work / name / (image.stem + '.hocr')
            jobs.append((image, hocr, lang))
            pages.append((name, lang, image, hocr))
    with ProcessPoolExecutor() as pool:
        list(pool.map(_ocr, jobs))

    scorers: dict[str, Scorer] = {}
    rows: dict[str, list[dict]] = defaultdict(list)
    for name, lang, image, hocr in pages:
        truth, uzn = image.with_suffix('.txt'), image.with_suffix('.uzn')
        if not (hocr.exists() and truth.exists() and uzn.exists()):
            continue
        scorer = scorers.setdefault(lang, Scorer([lang]))
        if (row := evaluate_page(scorer, hocr, truth, uzn)) is not None:
            row['page'] = image.stem
            rows[name].append(row)

    print("word accuracy on ISRI/UNLV 300 dpi binary scans (zoned text only)")
    print("  true: all OCR words; judged: words of two or more letters")
    print(
        f"  {'set':6} {'pages':>5} {'true':>6} {'est':>6} {'err':>6} {'corr':>5}"
        f" {'cover':>6} | {'theta*est':>9} {'err':>6} |"
        f" {'judged':>6} {'err':>6} {'corr':>5}"
    )
    everything: list[dict] = []
    for name, rs in [*sorted(rows.items()), ('all', None)]:
        rs = everything if rs is None else rs
        if rs is not everything:
            everything.extend(rs)
        mt, me, err, corr = _stats([(r['true_all'], r['est']) for r in rs])
        _, mte, terr, _ = _stats([(r['true_all'], r['theta_est']) for r in rs])
        cover = sum(r['low'] <= r['true_all'] <= r['high'] for r in rs) / len(rs)
        judged, _, jerr, jcorr = _stats([(r['true_words'], r['est']) for r in rs])
        print(
            f"  {name:6} {len(rs):5} {mt:6.3f} {me:6.3f} {err:6.3f} {corr:5.2f}"
            f" {cover:6.0%} | {mte:9.3f} {terr:6.3f} |"
            f" {judged:6.3f} {jerr:6.3f} {jcorr:5.2f}"
        )
    if args.verbose:
        print("\nworst estimates")
        everything.sort(key=lambda r: -abs(r['est'] - r['true_all']))
        for r in everything[:15]:
            print(
                f"  {r['page']:14} true {r['true_all']:.3f} est {r['est']:.3f}"
                f" [{r['low']:.3f}, {r['high']:.3f}] tokens {r['tokens']}"
            )


if __name__ == '__main__':
    main()
