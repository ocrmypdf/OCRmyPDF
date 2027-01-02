% SPDX-FileCopyrightText: 2026 James R. Barlow
% SPDX-License-Identifier: CC-BY-SA-4.0

(accuracy)=

# Estimated OCR accuracy

:::{versionadded} 17.16.0
:::

When OCRmyPDF finishes, it estimates how accurate the OCR was:

```none
Estimated OCR accuracy: 90-93% of words correct
```

It also names any pages where the OCR found little that looks like text:

```none
OCR found little plausible text on pages 281-284, 301
```

## What the estimate means

OCRmyPDF cannot know what is really printed on a page; if it did, it would
not need OCR. Instead, the estimate answers a different question: **how much
does the OCR output look like the kind of text people write?**

Text that people write has patterns. Its words come from a language, and
their letters follow each other in the order that language uses. Its numbers
are written in ways people write numbers: prices, dates, phone numbers,
quantities in a table. OCR that went wrong breaks these patterns. A smudge
read as `l1|i`, a photo read as a jumble of symbols, or `MACWORLO` where the
page said `MACWORLD`: none of these look like something a person wrote.

The estimate works for any language that Tesseract supports, and for pages of
tables and figures as well as prose. It learns what each language's words
look like from the word lists that come with Tesseract's language data, so it
judges a page against the languages you give with `-l`.

### Why a range, and not one percentage

The estimate is a range, such as 90-93%, because it is based on limited
evidence. The more text a document has, the more evidence there is, and the
narrower the range becomes. A long, clean document might give "99% of words
correct", because the range rounds to a single figure. A single page with a
few lines of text gives a wide range, such as 70-95%, because a few words can
only say so much.

The range is a 90% *credible interval*: given the evidence and how the
estimate was calibrated, the accuracy is likely to lie within it. Reporting a
single percentage would suggest more certainty than there is. In practice the
range is somewhat too narrow, so treat it as a guide to how much evidence
there was, not as a guarantee (see {ref}`accuracy-limitations`).

### What to do with it

- An estimate in the high 90s means the OCR text should be good for
  searching and copying.
- A lower estimate usually means a poor scan: low resolution, faint print,
  noise, or skew. Try scanning at 300 dpi or more, or the image cleaning
  options described in {ref}`image-processing`.
- A very low estimate on a document that is clearly text can also mean the
  wrong language was given with `-l`.
- Pages named as having little plausible text are often photos, drawings or
  blank pages, where that is expected. If they are pages of text, check them:
  the scan may be very poor, or the text may be in a language you did not
  give.

The estimate is only reported. It does not change the output, and nothing in
OCRmyPDF acts on it yet.

## When it is reported

The estimate is logged at the end of an OCR run, at the normal level of
detail. With `--quiet` it is not shown. With `-v 1`, OCRmyPDF also logs the
estimate for each page, and the evidence behind the document's estimate.

There is no estimate when no OCR is done, for example with `--ocr-engine
none`. Only pages that were OCRed in this run are counted, so pages left
alone by `--skip-text` or `--redo-ocr` because they already have text are not
part of the estimate.

## How it works

The estimate looks at each word of the OCR output in several ways, and each
gives some evidence for or against the word being what a person would write:

- **Characters**: whether the word contains characters that do not belong in
  text, such as unassigned or private-use characters, control codes, or the
  "replacement character" `�` that marks a broken encoding.
- **Shape**: whether the word is built the way words are. Mixing scripts,
  case flips (`hOuSe`), and letters mixed with digits (`l0O1`) are suspicious;
  numbers in the forms people write them (`1,234.56`, `2026-12-23`, `$12.50`)
  are not.
- **Letter order**: how well the order of its letters matches the language,
  using a model of which letters tend to follow which, built from the
  language's word list.
- **Vocabulary**: whether the word is in the language's word list.
- **The OCR engine's confidence**: how sure the engine was about the word.
- **Layout**: whether the word's size and position on the line are
  consistent with its neighbours.

Evidence is gathered line by line. Each line is judged to be text or not:
OCR of a photo or a drawing produces lines of garbage, while a line of real
text with one misread word is still a line of text. Within the lines that
are text, the estimate then judges how many of the words were read
correctly. The accuracy reported is the share of all words that are both in
lines of text and read correctly.

The evidence is combined with Bayesian statistics, which gives both an
estimate and how uncertain it is. Evidence from lines adds up to evidence
for a page, and pages add up to the document, so the same method rates a
line, a page or a document.

### How it was developed and tested

How much each kind of evidence counts was learned from examples, not set by
hand:

- **Real text in many languages**: the translated messages that come with
  Linux software, in 12 languages and several scripts, including Latin,
  Cyrillic, Greek, Arabic, Devanagari, Chinese, Japanese and Korean.
- **Damaged text**: the same text with damage that occurs in practice, such
  as misread letters, broken character encodings, and random strings.
- **Real OCR output**: Tesseract's OCR of pages rendered from known text,
  including tables and pages degraded to look like poor scans, and of photos
  and drawings with no text. Because the true text of these pages is known,
  the true accuracy of the OCR could be measured and compared with the
  estimate.

Once the calibration was done, the estimate was tested on pages it had not
learned from. The main test used the ISRI/UNLV OCR test set: 415 pages of
office documents scanned in the 1990s, including business letters,
government reports, legal documents, magazines and newspapers in English and
Spanish. These pages have accurate transcriptions. Measured against them,
Tesseract read 96.2% of words correctly. The estimate averaged 98.3%, and
the error on individual pages averaged 2.3 percentage points. On the pages
rendered as poor scans, the estimate followed the true accuracy from about
95% down to about 15%.

Tesseract and RapidOCR each have calibrations of their own for their
confidence scores, because the two engines express confidence differently.
For other OCR engines, the estimate is made from the text alone, and is less
precise.

(accuracy-limitations)=

## Limitations

- **The estimate tends to be a little high.** On the ISRI pages it was about
  2 percentage points too high on average. Many of the errors it misses are
  in numbers in tables, and in stray marks read from rules, borders and dirt,
  which it can judge only by the OCR engine's confidence.
- **The range is too narrow.** The true accuracy falls outside the range more
  often than one time in ten.
- **A plausible misreading is not detected.** If OCR reads "form" where the
  page said "from", the result is still a good English word. The estimate
  measures whether the text looks like text, not whether it is the text on
  the page.
- **Errors of layout are not detected.** If the OCR reads two columns across
  as if they were one, every word may be correct while the text reads in the
  wrong order.
- **Chinese, Japanese and Korean**: whether a line is text is judged well,
  but the accuracy of words within lines of text is not, because these
  languages do not separate words with spaces. For these languages the
  estimate of word accuracy says little, and the range is wide.
- **Unusual vocabulary**: names, product codes, chemical names and technical
  terms are not in the word lists, and lower the estimate somewhat even when
  they were read correctly.
- **The wrong language**: if a document's language is not among those given
  with `-l`, its words look unfamiliar, and the estimate is low even if the
  OCR was good.
- **Short pages**: a page with only a few lines gives too little evidence for
  a confident judgement, so it is not named as having little plausible text,
  even if what little OCR found there is garbage.
- **Punctuation**: OCR noise made only of punctuation, such as `%&' () "#`,
  gives little evidence either way.

## Language models

The models of each language are built from the word list in its Tesseract
`.traineddata` file, using Tesseract's `combine_tessdata` and `dawg2wordlist`
programs. These come with Tesseract on most systems. If they are missing, no
estimate is made, and OCR is not affected.

The first time a language is used, building its model takes a few seconds,
and OCRmyPDF logs:

```none
Building OCR plausibility model for language fra
```

The model is then cached, so later runs need not build it again. Each model
takes about half a megabyte. They are kept in OCRmyPDF's directory in the
user's cache:

- Linux and other Unix systems: `$XDG_CACHE_HOME/ocrmypdf/plausibility`, or
  `~/.cache/ocrmypdf/plausibility` if `XDG_CACHE_HOME` is not set
- macOS: `~/Library/Caches/ocrmypdf/plausibility`
- Windows: `%LOCALAPPDATA%\ocrmypdf\Cache\plausibility`

If that directory cannot be written, as for a service account without a home
directory, models are cached in a private directory under the system's
temporary directory instead. If neither can be written, the model is used
for the run and built again next time.

A cached model is marked with the language data it was built from. When the
language data is updated or replaced, for example by a software update or a
different `tessdata` directory, the model is built again, and the old one
removed. The cache can be deleted at any time; models are rebuilt as needed.

### Building models in advance

To build the models before they are needed, for example when preparing a
container image or a server, run:

```bash
python3 -m ocrmypdf.quality build eng fra
```

Name Tesseract languages as for `-l`; `eng+fra` also works. With no
languages named, every installed language that has a word list is built.
Languages already cached are skipped. Run the command as the user who will
run OCRmyPDF, so the models go to that user's cache.

### Docker and Snap

The Docker images build the models of their languages when the image is
built, so containers do not build them on each run. The models are kept in
the `app` user's cache, and can be read whichever user the container runs
as. If you add languages in an image of your own, build their models there
too (see {doc}`docker`). Otherwise, a container running as a user other than
`app` builds the model of each added language on every run.

The Snap package includes only English and orientation language data and
downloads other language packs on first use, so it builds each language's
model the first time it is used. The models are kept in
`~/snap/ocrmypdf/common/.cache`, so they survive updates of the snap.

## Using it from Python

The estimate is available to Python programs as {mod}`ocrmypdf.quality`,
which can also judge text from other sources, such as the existing text layer
of a PDF. This API is provisional, and may change in minor releases.

```python
from ocrmypdf.quality import Scorer

scorer = Scorer(['eng'])
evidence = scorer.evidence("The quick brown fox\njumps over the lazy dog\n")
print(evidence.rule())  # is it text?
print(evidence.accuracy())  # how many words are correct?
```
