% SPDX-FileCopyrightText: 2025 James R. Barlow
% SPDX-FileCopyrightText: 2026 Sviatoslav Barbutsa
% SPDX-License-Identifier: CC-BY-SA-4.0

# Cookbook

## Basic examples

### Help!

ocrmypdf has built-in help.

```bash
ocrmypdf --help
```

### Add an OCR layer and convert to PDF/A

```bash
ocrmypdf input.pdf output.pdf
```

### Add an OCR layer and output a standard PDF

```bash
ocrmypdf --output-type pdf input.pdf output.pdf
```

### Create a PDF/A with all color and grayscale images converted to JPEG

```bash
ocrmypdf --output-type pdfa --pdfa-image-compression jpeg input.pdf output.pdf
```

### Reduce JPEG quality with the optimizer

This is the recommended way to shrink JPEG content in the output. The
optimizer applies regardless of `--output-type`, so it works on both
plain PDFs and Ghostscript-produced PDF/A files.

```bash
ocrmypdf --optimize 2 --jpeg-quality 60 input.pdf output.pdf
```

### Modify a file in place

The file will only be overwritten if OCRmyPDF is successful.

```bash
ocrmypdf myfile.pdf myfile.pdf
```

### Correct page rotation

OCR will attempt to automatic correct the rotation of each page. This
can help fix a scanning job that contains a mix of landscape and
portrait pages.

```bash
ocrmypdf --rotate-pages myfile.pdf myfile.pdf
```

You can increase (decrease) the parameter `--rotate-pages-threshold` to
make page rotation more (less) aggressive. The threshold number is the
ratio of how confidence the OCR engine is that the document image should
be changed, compared to kept the same. The default value is quite
conservative; on some files it may not attempt rotations at all unless
it is very confident that the current rotation is wrong. A lower value
of `2.0` will produce more rotations, and more false positives. Run with
`-v1` to see the confidence level for each page to see if there may be a
better value for your files.

If the page is \"just a little off horizontal\", like a crooked picture,
then you want `--deskew`. `--rotate-pages` is for when the cardinal
angle is wrong.

### OCR languages other than English

OCRmyPDF assumes the document is in English unless told otherwise. OCR
quality may be poor if the wrong language is used.

```bash
ocrmypdf -l fra LeParisien.pdf LeParisien.pdf
ocrmypdf -l eng+fra Bilingual-English-French.pdf Bilingual-English-French.pdf
```

Language packs must be installed for all languages specified. See
`Installing additional language packs <lang-packs>`{.interpreted-text
role="ref"}.

Unfortunately, the Tesseract OCR engine has no ability to detect the
language when it is unknown.

### Produce PDF and text file containing OCR text

This produces a file named \"output.pdf\" and a companion text file
named \"output.txt\".

```bash
ocrmypdf --sidecar output.txt input.pdf output.pdf
```

:::{note}
The sidecar file contains the **OCR text** found by OCRmyPDF. If the
document contains pages that already have text, that text will not
appear in the sidecar. Pages skipped because of `--pages`, `--skip-big`
or `--tesseract-timeout` contribute no OCR text, but the sidecar can
still contain skip markers.

For example, with `--pages 1` on a three-page scan, the text of page 1
is followed by a form feed (`\f`) and `[OCR skipped on page(s) 2-3]`.
Consecutive skipped pages can share one marker, so splitting the file
on form feeds does not always give one entry per page. If a program will
read the file, use the [JSON sidecar](#json-sidecar) instead.

To extract all text from a PDF, whether generated from OCR or otherwise,
use a program like Poppler\'s `pdftotext` or `pdfgrep`.
:::

(json-sidecar)=

### Save the text of each page as JSON

:::{versionadded} 17.17.0
:::

Use `--sidecar-format json` when a program needs to know which text belongs
to which page, or why a page has no text:

```bash
ocrmypdf --skip-text --sidecar output.json --sidecar-format json input.pdf output.pdf
```

`pages` has one entry for every page of the input file, in order:

```json
{
  "schema_version": 1,
  "ocrmypdf_version": "17.17.0",
  "ocr_engine": {"name": "Tesseract OCR", "version": "5.5.1"},
  "languages": ["eng"],
  "page_count": 2,
  "parameters": {
    "pages": null,
    "mode": "skip",
    "skip_big": null,
    "tesseract_timeout": 180.0
  },
  "pages": [
    {"page": 1, "status": "ocr", "reason": null, "text": "Hello world\n"},
    {"page": 2, "status": "has_text", "reason": "page already has text", "text": null}
  ]
}
```

| `status` | Meaning |
|----------|---------|
| `ocr` | OCR ran. `text` is what it found. It is empty if nothing was found, as on most blank pages. |
| `skipped` | OCR was not tried: the page was not in `--pages`, OCR was turned off, or the page was blank and an option like `--deskew` was used. |
| `has_text` | The page already had text and `--skip-text` was used. |
| `too_big` | The page was larger than `--skip-big`, or too large for Tesseract. |
| `timeout` | OCR took longer than `--tesseract-timeout`. |

`text` is `null` unless the status is `ocr`. `reason` is a short explanation
for people, and its wording can change. `parameters.pages` lists the pages
chosen with `--pages`, or is `null` when all pages were wanted.

New fields and new `status` values can be added at any time. `schema_version`
goes up when a change could break programs that read the file.

### Produce OCR text without a PDF

Use `--output-type=none` with an explicit `--sidecar` filename. The
command still requires an output argument. On Linux and macOS, use
`/dev/null` for that argument:

```bash
ocrmypdf --sidecar output.txt --output-type=none input.pdf /dev/null
```

On Windows, use `nul` instead of `/dev/null`.

Only the sidecar is saved. If you use `-` as the output argument instead,
redirect stdout away from the terminal; OCRmyPDF checks for a terminal
even when PDF output is disabled. The sidecar contains newly recognized
OCR text, not text that was already present in the input PDF.

### OCR images, not PDFs

#### Option: use Tesseract

If you are starting with images, you can just use Tesseract directly to
convert images to PDFs:

```bash
tesseract my-image.jpg output-prefix pdf
```

```bash
# When there are multiple images
tesseract text-file-containing-list-of-image-filenames.txt output-prefix pdf
```

Tesseract\'s PDF output is quite good -- OCRmyPDF uses it internally, in
some cases. However, OCRmyPDF has many features not available in
Tesseract like image processing, metadata control, and PDF/A generation.

#### Option: use img2pdf

You can also use a program like
[img2pdf](https://gitlab.mister-muffin.de/josch/img2pdf) to convert your
images to PDFs, and then pipe the results to run ocrmypdf. The `-` tells
ocrmypdf to read standard input.

```bash
img2pdf my-images*.jpg | ocrmypdf - myfile.pdf
```

`img2pdf` is recommended because it does an excellent job at generating
PDFs without transcoding images.

#### Option: use OCRmyPDF (single images only)

For convenience, OCRmyPDF can also convert single images to PDFs on its
own. If the resolution (dots per inch, DPI) of an image is not set or is
incorrect, it can be overridden with `--image-dpi`. (As 1 inch is 2.54
cm, 1 dpi = 0.39 dpcm).

```bash
ocrmypdf --image-dpi 300 image.png myfile.pdf
```

If you have multiple images, you must use `img2pdf` to convert the
images to PDF.

#### Not recommended

We caution against using ImageMagick or Ghostscript to convert images to
PDF, since they may transcode images or produce downsampled images,
sometimes without warning.

(image-processing)=

## Image processing

OCRmyPDF perform some image processing on each page of a PDF, if
desired. The same processing is applied to each page. It is suggested
that the user review files after image processing as these commands
might remove desirable content, especially from poor quality scans.

-   `--rotate-pages` attempts to determine the correct orientation for
    each page and rotates the page if necessary.
-   `--remove-background` attempts to detect and remove a noisy
    background from grayscale or color images. Monochrome images are
    ignored. This should not be used on documents that contain color
    photos as it may remove them.
-   `--deskew` will correct pages that were scanned at a skewed angle by
    rotating them back into place.
-   `--clean` uses [unpaper](https://www.flameeyes.eu/projects/unpaper)
    to clean up pages before OCR, but does not alter the final output.
    This makes it less likely that OCR will try to find text in
    background noise.
-   `--clean-final` uses unpaper to clean up pages before OCR and
    inserts the page into the final output. You will want to review each
    page to ensure that unpaper did not remove something important.
-   `--force-grayscale` converts color pages in the final PDF to grayscale.
    It uses contrast-preserving decolorization so that text, highlights, and
    stamps with similar luminance remain distinguishable. The image sent to
    the OCR engine remains in color. Pages that OCRmyPDF does not rasterize
    keep their color: those left out by `--pages` or `--skip-text`, and pages
    that contain only vector graphics.

:::{note}
In many cases image processing will rasterize PDF pages as images,
potentially losing quality. Pages drawn only with vector graphics, with no
images or text, are left as they are: they are likely produced digitally, so
`--deskew`, `--clean-final` and `--remove-background` have no effect on them,
but they are still OCRed in case they contain text converted to outlines.
:::

:::{warning}
`--clean-final`, `--force-grayscale`, and `--remove-background` may leave
undesirable visual artifacts in some images where their algorithms have
shortcomings. Files should be visually reviewed after using these options.
:::

### Example: OCR and correct document skew (crooked scan)

Deskew:

```bash
ocrmypdf --deskew input.pdf output.pdf
```

Use `--deskew` if text copied or extracted from the output comes out in
fragments or in the wrong order. When long lines of text are tilted by about 2
degrees or more, some programs, including Firefox and Poppler's `pdftotext`,
split each line into pieces, even if OCR recognized the words correctly. Other
programs, such as Chromium, read the same file correctly. Straightening the
page before OCR avoids the problem.

Image processing commands can be combined. The order in which options
are given does not matter. OCRmyPDF always applies the steps of the
image processing pipeline in the same order (rotate, remove background,
deskew, clean, force grayscale).

```bash
ocrmypdf --deskew --clean --rotate-pages input.pdf output.pdf
```

Don\'t actually OCR my PDF
--------------------------

If you set `--ocr-engine none` OCRmyPDF will skip OCR entirely. This works if
all you want is PDF/A conversion or image processing such as `--clean`.

```bash
ocrmypdf --ocr-engine none --output-type pdfa input.pdf output.pdf
```

`--ocr-engine none` cannot detect page orientation or skew, so
`--rotate-pages` and `--deskew` have no effect with it. To rotate or deskew
pages without adding a text layer, use `--tesseract-timeout 0` instead.
Tesseract will still be used to measure orientation and skew, but will not
OCR the page.

```bash
ocrmypdf --tesseract-timeout 0 --rotate-pages --deskew input.pdf output.pdf
```

:::{versionchanged} v17.0.0

Prior to this version, `--tesseract-timeout 0` was recommended as the general
idiom to turn off OCR. `--ocr-engine none` is now preferred, except when
rotating or deskewing pages.

:::

:::{versionchanged} v14.1.0

Prior to this version, `--tesseract-timeout 0` would prevent other uses
of Tesseract, such as deskewing, from working. This is no longer the
case. Use `--tesseract-non-ocr-timeout` to control the timeout for
non-OCR operations, if needed.
:::

### Remove the OCR text layer from my PDF

To remove the invisible OCR text layer while keeping the original pages
exactly as they are -- no rasterizing, no change to images or visible
content, and a smaller output file -- use `--mode strip`:

```bash
ocrmypdf --mode strip input.pdf output.pdf
```

Why would you want to do this? Perhaps you have a PDF where OCR failed to
produce useful results and you simply want to get rid of it.

`--mode strip` removes only text that cannot be seen. This is text drawn as
*invisible* (PDF text render mode 3), which is how OCRmyPDF and most OCR tools
add a searchable layer over a scanned page. It is also text under an opaque
image that covers the whole page, which is how some OCR products -- and OCRmyPDF
v2.2 and earlier -- hide it.

To strip *all* text, including visible text, rasterize the whole page
into a \"bag of images\" PDF instead (this rebuilds every page as an image,
so the file usually grows and vector content is lost):

```bash
ocrmypdf --ocr-engine none --force-ocr input.pdf output.pdf
```

### Optimize images without performing OCR

You can also optimize all images without performing any OCR:

```bash
ocrmypdf --ocr-engine none --optimize 3 --skip-text input.pdf output.pdf
```

## Using v17 features

### Select a rasterizer

:::{versionadded} 17.0.0
:::

OCRmyPDF can use pypdfium2 or Ghostscript to rasterize PDF pages. pypdfium2
is generally faster and is preferred when available.

```bash
# Automatic selection (default) - prefers pypdfium when available
ocrmypdf --rasterizer auto input.pdf output.pdf

# Explicitly use pypdfium2 (requires pip install pypdfium2)
ocrmypdf --rasterizer pypdfium input.pdf output.pdf

# Explicitly use Ghostscript
ocrmypdf --rasterizer ghostscript input.pdf output.pdf
```

(rapidocr-engine)=

### Use RapidOCR instead of Tesseract

:::{versionadded} 17.14.0
:::

[RapidOCR](https://github.com/RapidAI/RapidOCR) runs PaddleOCR's PP-OCR
text detection and recognition models on ONNX Runtime, on the CPU. It is an
optional engine, installed with OCRmyPDF's `rapidocr` extra and selected with
`--ocr-engine rapidocr`. Tesseract need not be installed.

```bash
# Install the ocrmypdf command with RapidOCR
uv tool install 'ocrmypdf[rapidocr]'
# Or add it to a project, or install it into the active virtual environment
uv add 'ocrmypdf[rapidocr]'
uv pip install 'ocrmypdf[rapidocr]'

ocrmypdf --ocr-engine rapidocr input.pdf output.pdf
ocrmypdf --ocr-engine rapidocr --rotate-pages --deskew -l deu scan.pdf output.pdf
```

`pip install 'ocrmypdf[rapidocr]'` works too. Quote the extra, so that your
shell does not treat the brackets as a wildcard.

RapidOCR often reads numbers, codes and short table cells more accurately
than Tesseract, so it is worth trying on tables, forms and lab reports.
Tables are read row by row in the sidecar text, and prose in columns.

Things to know:

- **Languages.** `-l` takes Tesseract's language codes. The bundled
  PP-OCRv6 model reads English, Chinese (`chi_sim`, `chi_tra`), Japanese and
  about 45 Latin-script languages, such as `deu`, `fra`, `spa`, `ita`, `por`,
  `nld`, `pol`, `ces` and `tur`. Korean, Cyrillic (`rus`, `ukr`, `bul`,
  ...), Arabic-script (`ara`, `fas`, `urd`), Devanagari (`hin`, `mar`, `nep`),
  Thai, Greek, Tamil and Telugu use separate models, which RapidOCR
  downloads from ModelScope the first time they are needed, into its own
  package directory. That needs network access and a writable install. To
  download them in advance, for example before going offline, run
  `python -m ocrmypdf.builtin_plugins.rapidocr_ocr download kor rus` with the
  languages you need. RapidOCR uses one recognition model at a time, so `-l`
  may combine languages read by the same model only; English may be added to
  any.
- **Download size.** The `rapidocr` package (a 27 MB wheel) bundles the
  PP-OCRv6 small detection (9.5 MB) and recognition (21 MB) models and a
  0.6 MB line classifier, which OCRmyPDF does not use. `onnxruntime` is a
  24 MB wheel, 63 MB installed, and RapidOCR's dependency
  `opencv-python-headless` takes about 150 MB installed. All told, the extra
  adds about 340 MB to an installation. Each additional language model is
  7.5 to 16 MB, stored in `site-packages/rapidocr/models`. The Docker
  images do not include RapidOCR, but you can
  {ref}`build one that does <docker-rapidocr>`.
- **Model directory.** To keep the models somewhere other than RapidOCR's
  package directory, for example because it is read-only or to share models
  between installations, give `--rapidocr-model-dir DIR`, set the
  `OCRMYPDF_RAPIDOCR_MODEL_DIR` environment variable, or pass
  `rapidocr_model_dir=` to `ocrmypdf.ocr()`. The directory holds all of
  RapidOCR's models, including the ones it otherwise bundles, and the page
  orientation model; any that are missing are downloaded into it on first
  use. `python -m ocrmypdf.builtin_plugins.rapidocr_ocr download --model-dir
  DIR kor` fills it in advance.
- **Image size.** Pages whose longer side exceeds `--rapidocr-max-side-len`
  pixels (default 2000, about 180 dpi for a Letter page scanned at 300 dpi)
  are downscaled before RapidOCR finds text, with a Lanczos filter so that
  thin strokes survive. Raising it may help with very small print, at the
  cost of speed and memory.
- **Orientation and deskew.** `--rotate-pages` and `--deskew` work without
  Tesseract. Skew is measured from the angle of the detected lines. For
  orientation, the shape of the detected lines shows whether a page is
  sideways, and PaddlePaddle's PP-LCNet_x1_0_doc_ori page orientation model
  (6.8 MB, Apache-2.0) says which way; an upside down page, or a sideways one
  the model is unsure of, is confirmed by reading the longest lines both ways
  up. A page is turned only when both agree, so upright charts, maps and
  covers stay as they are. The model downloads from Hugging Face on first
  use, into RapidOCR's model directory, or OCRmyPDF's user cache directory
  if that cannot be written; without it, orientation is judged by reading
  lines both ways up on every page, which takes a few seconds longer per page.
  Confidence is on Tesseract's scale, so `--rotate-pages-threshold` keeps its
  meaning: clear agreement scores about 27, and the default threshold of 14
  leaves doubtful pages alone. Lines that are upside down on an otherwise
  upright page are not read correctly.
- **Renderer.** Only the default fpdf2 renderer is supported;
  `--pdf-renderer sandwich` is rejected.
- **Cost.** RapidOCR uses much more CPU and memory than Tesseract: roughly
  four times the CPU time per page, and about 1.2 GB of memory per worker
  at the default `--rapidocr-max-side-len` (about 2 GB at 4000). On a
  machine with many cores and limited memory, reduce `--jobs`.
- **Plugins.** A plugin can prepare the image RapidOCR reads, for example to
  remove marks that hide text from it on a particular kind of document. See
  {ref}`rapidocr-plugins`.

### PDF/A without Ghostscript

:::{versionadded} 17.0.0
:::

OCRmyPDF can often produce PDF/A without using Ghostscript for conversion:
it adds the PDF/A structures itself and checks the result with pikepdf's
PDF/A validator, and only uses Ghostscript for files that fail the check.
This is faster and avoids some Ghostscript limitations.

:::{versionchanged} 17.13.0
The check is made by pikepdf's PDF/A validator (`pikepdf.pdfa`); veraPDF is
no longer needed.
:::

```bash
# Best-effort PDF/A: speculative conversion, then Ghostscript, then plain PDF
ocrmypdf --output-type auto input.pdf output.pdf

# Required PDF/A: speculative conversion, then Ghostscript
ocrmypdf --output-type pdfa input.pdf output.pdf

# Required PDF/A without Ghostscript: fail if the validator does not approve
ocrmypdf --output-type pdfa --pdfa-backend internal input.pdf output.pdf

# Always convert with Ghostscript
ocrmypdf --output-type pdfa --pdfa-backend ghostscript input.pdf output.pdf

# A specific image compression also needs Ghostscript, and selects it
ocrmypdf --output-type pdfa --pdfa-image-compression lossless input.pdf output.pdf
```

### Using --mode instead of legacy flags

:::{versionadded} 17.0.0
:::

The `--mode` (`-m`) flag consolidates OCR behavior options:

```bash
# Instead of --skip-text
ocrmypdf --mode skip input.pdf output.pdf

# Instead of --force-ocr
ocrmypdf --mode force input.pdf output.pdf

# Instead of --redo-ocr
ocrmypdf --mode redo input.pdf output.pdf

# Short form
ocrmypdf -m skip input.pdf output.pdf
```

The legacy flags continue to work as aliases.

### Process only certain pages

You can ask OCRmyPDF to only apply [image processing](#image-processing)
and OCR to certain pages.

```bash
ocrmypdf --pages 2,3,13-17 input.pdf output.pdf
```

Hyphens denote a range of pages and commas separate page numbers. If you
prefer to use spaces, quote all of the page numbers:
`--pages '2, 3, 5, 7'`.

The token `end` (case-insensitive) is an alias for the last page in the
document. For example, `--pages 3-end` OCRs from page 3 through the
final page, and `--pages end` OCRs only the last page:

```bash
ocrmypdf --pages 3-end input.pdf output.pdf
ocrmypdf --pages end input.pdf output.pdf
```

OCRmyPDF will warn if your list of page numbers contains duplicates or
overlapping pages. (Repeated page numbers are de-duplicated automatically,
since the underlying set of pages is what matters.) OCRmyPDF does not
currently account for document page numbers, such as an introduction
section of a book that uses Roman numerals. It simply counts the number
of virtual pieces of paper since the start. If your list of pages is out
of numerical order, OCRmyPDF will sort it for you.

Regardless of the argument to `--pages`, OCRmyPDF will optimize all
pages/images in the file and convert it to PDF/A, unless you disable
those options. Both of these steps are \"whole file\" operations. In
this example, we want to OCR only the title and otherwise change the PDF
as little as possible:

```bash
ocrmypdf --pages 1 --output-type pdf --optimize 0 input.pdf output.pdf
```

## Redo existing OCR

To redo OCR on a file OCRed with other OCR software or a previous
version of OCRmyPDF and/or Tesseract, you may use the `--redo-ocr`
argument. (Normally, OCRmyPDF will exit with an error if asked to modify
a file with OCR.)

This may be helpful for users who want to take advantage of accuracy
improvements in Tesseract for files they previously OCRed with an
earlier version of Tesseract and OCRmyPDF.

```bash
ocrmypdf --redo-ocr input.pdf output.pdf
```

This method will replace OCR without rasterizing, reducing quality or
removing vector content. If a file contains a mix of pure digital text
and OCR, digital text will be ignored and OCR will be replaced. As such
this mode is incompatible with image processing options, since they
alter the appearance of the file.

Some OCR software draws visible text with an opaque image on top. Files
produced by ABBYY FineReader or by OCRmyPDF v2.2 or earlier, for example, may be
internally represented this way. This OCR is replaced too, if the image covers
the whole page. In some other cases, existing OCR cannot be detected or replaced.

If `--redo-ocr` does not work, you can use `--force-ocr`, which will
force rasterization of all pages, potentially reducing quality or losing
vector content.

Improving OCR quality
---------------------

The [Image processing](#image-processing) features can improve OCR
quality.

Rotating pages and deskewing helps to ensure that the page orientation
is correct before OCR begins. Removing the background and/or cleaning
the page can also improve results. The `--oversample DPI` argument can
be specified to resample images to higher resolution before attempting
OCR; this can improve results as well. If deskewing or final cleaning
rebuilds the visible page, its image returns to the resolution OCRmyPDF
would use without oversampling. With `--mode force` (`--force-ocr`), the
oversampled image is also used in the output.

OCR quality will suffer if the resolution of input images is not correct
(since the range of pixel sizes that will be checked for possible fonts
will also be incorrect).

## PDF optimization

If you scan at 600 DPI to recognize small print but want to deliver a
300 DPI copy, use `--output-dpi`:

```bash
ocrmypdf --output-dpi 300 scan.pdf searchable.pdf
```

OCR runs at its usual resolution. The output uses fewer pixels for the
scan, keeping the page size and the position of the searchable text.
An image below 300 DPI keeps its pixels. In Python, pass `output_dpi=300`
to `ocrmypdf.ocr()`.

The cap applies throughout the output document, including with `--optimize 0`.
When the same image is drawn at several sizes, OCRmyPDF sizes it for its
largest placement. Smaller copies can therefore have a higher effective DPI.
Images used by annotations, patterns, glyphs, or soft masks keep their original
pixels. So do images with transparency, masks, or unsupported color encodings.
JBIG2 images need `jbig2dec` to be resized. Black-and-white scans may take
more space because OCRmyPDF uses gray pixels to preserve thin strokes when
reducing their resolution.

By default OCRmyPDF will attempt to perform lossless optimizations on
the images inside PDFs after OCR is complete. Optimization is performed
even if no OCR text is found.

The `--optimize N` (short form `-O`) argument controls optimization,
where `N` ranges from 0 to 3 inclusive, analogous to the optimization
levels in the GCC compiler. `-O1` is the default.

For further details, see the section on [PDF optimization](optimizer).

```bash
ocrmypdf --optimize 3 in.pdf out.pdf  # Make it small
```

Some users may consider enabling lossy JBIG2. See:
`jbig2-lossy`{.interpreted-text role="ref"}.

:::{note}
Image processing and PDF/A conversion can also introduce lossy
transformations to your PDF images, even when `--optimize 1` is in use.
:::

Digitally signed PDFs
---------------------

OCRmyPDF cannot preserve digital signatures in PDFs and also add OCR to
them. By default, it will refuse to modify a signed PDF regardless of
other settings. You can override this behavior with
`--invalidate-digital-signatures`; as the name suggests, any digital
signatures will be invalidated.

OCRmyPDF cannot open documents that are encrypted with a digital
certificate.

Versions of OCRmyPDF prior to 14.4.0 would invalidate existing digital
signatures without warning.
