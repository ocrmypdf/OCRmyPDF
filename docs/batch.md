% SPDX-FileCopyrightText: 2022 James R. Barlow
% SPDX-License-Identifier: CC-BY-SA-4.0

Batch processing
================

This article provides information about running OCRmyPDF on multiple
files or configuring it as a service triggered by file system events.

Planning a large scanning job
-----------------------------

For several hundred pages, keep the original scans if you may need to redo
OCR or adjust image processing later. Scanning at around 300 dpi with
deskewing enabled usually gives Tesseract enough detail; do any scanner-side
postprocessing before creating the PDFs.

For the output, `--optimize 2` can reduce file size without lowering the scan
resolution. Adjusting JPEG quality often preserves useful text detail better
than downsampling the whole page, but inspect a few representative pages
before choosing aggressive compression. See {doc}`performance` for memory and
DPI tradeoffs and {doc}`optimizer` for the optimization levels.

Batch jobs
----------

Consider using the excellent [GNU
Parallel](https://www.gnu.org/software/parallel/) to apply OCRmyPDF to
multiple files at once.

Both `parallel` and `ocrmypdf` will try to use all available processors.
To maximize parallelism without overloading your system with processes,
consider using `parallel -j 2` to limit parallel to running two jobs at
once.

This command will run `ocrmypdf` on all files named `*.pdf` in the
current directory and write them to the previously created `output/`
folder. It will not search subdirectories.

The `--tag` argument tells parallel to print the filename as a prefix
whenever a message is printed, so that one can trace any errors to the
file that produced them.

:::{code} bash
parallel --tag -j 2 ocrmypdf '{}' 'output/{}' ::: *.pdf
:::

OCRmyPDF automatically repairs PDFs before parsing and gathering
information from them.

### Writing your own batch script

There is no single batch script that suits everyone, so OCRmyPDF does not
provide one. Instead, we suggest asking an AI coding assistant to write a
script for your needs, and giving it this page. Whether you or an assistant
write the script, consider the following.

**Start from the watcher.** The {ref}`folder watcher <watcher>` that comes with
OCRmyPDF already covers many applications, and may be all you need. Even if you
do not need a watched folder, consider basing your script on
[its source code](https://github.com/ocrmypdf/OCRmyPDF/blob/main/src/ocrmypdf/watcher.py).
It already handles output layout, file name conflicts, archiving or deleting
originals, incomplete files, and errors in individual files.

**Decide these for your files:**

-   **Settings.** Which languages are present? Do pages need `--rotate-pages`,
    `--deskew` or `--clean`? How much does file size matter (`--optimize`)?
    Try the settings on a few typical files before processing them all.
-   **CPU limits.** Each `ocrmypdf` process uses all CPU cores by default. If you
    run several at once, set `--jobs` so that the number of processes times
    `--jobs` is about the number of cores. Many small files benefit from
    several processes; a few long files benefit from a higher `--jobs`.
-   **Memory and disk limits.** Peak memory depends on the number of pixels in
    the largest page and the number of pages processed at once, not on the
    size of the file. See [Performance](performance.md) for estimates.
    Temporary files can be much larger than the input; see
    {ref}`tmpdir <tmpdir>`.
-   **Largest expected file.** What are the largest file and page count? Decide
    on a time limit for each file, and what to do with files that exceed it.
    `--tesseract-timeout` limits OCR time per page.
-   **Large images.** Are there large images, such as maps, drawings or
    photos? If they can be downsampled for OCR, use `--max-ocr-image-mpixels`,
    which does not change the visible page. If they do not need OCR, use
    `--skip-big` to exempt those pages.
-   **PDF/A.** Do you need PDF/A, for example for archiving? If not,
    `--output-type pdf` is faster and changes the file less. If you do, use
    `--output-type pdfa`, since the default, `auto`, may produce an
    ordinary PDF when it cannot produce PDF/A.
-   **Encryption.** OCRmyPDF does not accept encrypted files. Skip and
    report them, or decrypt them first if you have the password and are
    permitted to.
-   **Prior OCR and existing text.** By default, OCRmyPDF stops with an error
    if a page already has text. Choose `--skip-text` to leave such pages alone,
    `--redo-ocr` to replace existing OCR, or `--force-ocr` to rasterize every
    page, which loses vector content and usually makes files larger.
-   **Digital signatures.** Adding OCR invalidates a digital signature, so
    OCRmyPDF refuses signed files by default. Usually these should be skipped
    or copied unchanged. Use `--invalidate-digital-signatures` only if
    losing the signatures is acceptable.

**General guidance:**

-   Keep the output file tree disjoint from the input: neither should be inside
    the other. Otherwise, the script may process its own output. Do not modify
    files in place unless you have a backup.
-   Do not delete or move an original until OCRmyPDF succeeds and the output
    file exists.
-   Check the result of every file. On the command line, use the
    {ref}`exit code <return-codes>` to tell apart files that
    already have text, are encrypted, or failed. In Python, {func}`ocrmypdf.ocr`
    raises an exception for most of these. One bad file should not stop the
    batch.
-   Log the outcome of each file, and list the failures at the end.
-   Make the script safe to stop and restart, by skipping files that already
    have output.
-   Decide what happens when two inputs would have the same output name.
-   Pass file names as separate arguments rather than building a shell
    command, because names may contain spaces, quotes or other special
    characters.
-   If the files come from people you do not trust, see {ref}`untrusted-pdfs`.
-   Test on a copy of a small sample, including some unusual files, and look
    at the output before starting a large batch.

### Huge batch jobs

If you have thousands of files to work with, contact the author.
Consulting work related to OCRmyPDF helps fund this open source project
and all inquiries are appreciated.

Hot (watched) folders
---------------------

(watcher)=

### Watched folders with the OCRmyPDF watcher

OCRmyPDF includes a folder watcher, `ocrmypdf.watcher`. It needs some extra
packages, which are installed with the `watcher` extra. It may be used
natively or may run in a Docker container. Native instances tend to give
better performance. The watcher works on all platforms.

:::{versionchanged} 17.16
The watcher is now part of the `ocrmypdf` package; run it with
`python3 -m ocrmypdf.watcher`. The old script, `misc/watcher.py`, and
`/app/watcher.py` in the Docker image, still work but are deprecated and
will be removed in a future release.
:::

:::{code} bash
# Using uv (recommended)
uv sync --extra watcher

# Or using pip
pip3 install ocrmypdf[watcher]

env OCR_INPUT_DIRECTORY=/mnt/input-pdfs \
    OCR_OUTPUT_DIRECTORY=/mnt/output-pdfs \
    OCR_OUTPUT_STRUCTURE=YEAR_MONTH \
    python3 -m ocrmypdf.watcher
:::

:::{list-table} Watcher environment variables
---
header-rows: 1
---

* - Environment variable
  - Description
* - OCR\_INPUT\_DIRECTORY
  - Set input directory to monitor (recursive)
* - OCR\_OUTPUT\_DIRECTORY
  - Set output directory (should not be under input)
* - OCR\_ARCHIVE\_DIRECTORY
  - Set archive directory for processed originals (should not be under input, requires `OCR_ON_SUCCESS_ARCHIVE` to be set)
* - OCR\_ON\_SUCCESS\_DELETE
  - Delete the input file if the exit code is 0 (OK). Takes precedence over `OCR_ON_SUCCESS_ARCHIVE` if both are set.
* - OCR\_ON\_SUCCESS\_ARCHIVE
  - Move the processed original file to `OCR_ARCHIVE_DIRECTORY` if the exit code is 0 (OK). Note that `OCR_ON_SUCCESS_DELETE` takes precedence over this option, i.e. if both options are set, the input file will be deleted.
* - OCR\_OUTPUT\_STRUCTURE (`--output-structure`)
  - How output (and archived) files are laid out under their destination
    directory. One of `FLAT` (default; all files directly in the
    destination directory), `YEAR_MONTH` (`{destination}/{year}/{month}/{filename}`),
    or `HIERARCHY` (mirrors the input directory tree, e.g.
    `input/a/b/c.pdf` → `{destination}/a/b/c.pdf`). Applies to both
    `OCR_OUTPUT_DIRECTORY` and `OCR_ARCHIVE_DIRECTORY`.
* - OCR\_ON\_CONFLICT (`--on-conflict`)
  - What to do when the intended destination file already exists. One of
    `SUFFIX` (default; write `name (1).pdf`, `name (2).pdf`, ... in the OS
    style), `SKIP` (log and leave the file unprocessed), or `OVERWRITE`
    (replace the existing file, the previous default behavior). Applies to
    both `OCR_OUTPUT_DIRECTORY` and `OCR_ARCHIVE_DIRECTORY`.
* - OCR\_OUTPUT\_DIRECTORY\_YEAR\_MONTH
  - **Deprecated** in favor of `OCR_OUTPUT_STRUCTURE=YEAR_MONTH`. Still
    honored, and logs a deprecation warning; if both variables are set,
    `OCR_OUTPUT_STRUCTURE` takes precedence.
* - OCR\_DESKEW
  - Apply deskew to crooked input PDFs
* - OCR\_JSON\_SETTINGS
  - A JSON string specifying any other fields of `ocrmypdf.OcrOptions`, e.g. `'OCR_JSON_SETTINGS={"rotate_pages": true, "optimize": "3"}'`. Set languages with `languages`, which takes a list: `{"languages": ["deu", "eng"]}`.
* - OCR\_POLL\_NEW\_FILE\_SECONDS
  - Seconds between looks at new files, and the wait before a file that looks
    incomplete is checked again (default 1). The wait doubles after each check.
* - OCR\_SETTLE\_SECONDS
  - Seconds that a new file must stay unchanged before it is opened (default 5)
* - OCR\_RETRIES\_LOADING\_FILE
  - How many times to check a file that looks incomplete again (default 5)
* - OCR\_USE\_POLLING
  - Set to 1 to poll for new files instead of using filesystem events
* - OCR\_LOGLEVEL
  - Level of log messages (DEBUG, INFO, WARNING, ERROR, CRITICAL)
:::

#### Files already in the input directory

The watcher only processes files that are added while it is running. It ignores
files that were in the input directory when it started, and does not retry a
file that failed. To process a backlog, start the watcher with an empty input
directory and `OCR_USE_POLLING=1`, then move or copy the files in.

Polling matters if you add whole folders. Without it, the watcher may miss
files inside a folder that is moved or copied into the input directory.

#### When a new file is processed

A new file is not processed at once, because it may still be being written. The
watcher logs each of these decisions:

1. It waits until the size and modification time of the file have not changed
   for `OCR_SETTLE_SECONDS`. It does not open the file before that. Other files
   can be processed meanwhile.
2. It then checks that the PDF is complete. If so, it is processed.
3. If not, it is checked again after 1, 2, 4, 8 and 16 seconds, with the default
   settings. Whenever the file changes, the watcher starts again at step 1.
4. If the file is still incomplete, the watcher processes what can be read. If
   the end of the file is missing, it keeps the original, even if
   `OCR_ON_SUCCESS_DELETE` or `OCR_ON_SUCCESS_ARCHIVE` is set.

A file that is empty or cannot be read at all is left alone until it changes.
The original is also kept if it changes during OCR.

If your scanner pauses for long periods while it writes a file, increase
`OCR_SETTLE_SECONDS`.

#### File names and network shares

One could configure a networked scanner or scanning computer to drop
files in the watched folder.

Output and archive filenames, and any directory components generated by
`OCR_OUTPUT_STRUCTURE`, are sanitized for compatibility with the output
filesystem: characters that are illegal on Windows or SMB shares
(`<>:"/\|?*` and control characters) are replaced with `_`, trailing dots
and spaces are stripped, and reserved DOS device names (`CON`, `PRN`,
`AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`) are prefixed with `_`. This is
done unconditionally because the output directory may sit on a more
restrictive filesystem (e.g. an SMB share) than the input side, even when
the watcher itself runs on Linux or macOS.

:::{note}
If you write output to an SMB share and mount it on a Windows client, newly
written files may not appear immediately in Windows Explorer or `dir`. This
is the SMB client's own directory and file-info cache
(`DirectoryCacheLifetime` / `FileInfoCacheLifetime`, ~10 seconds by
default), not a delay introduced by the watcher. It can be tuned on the
client, e.g. with `Set-SmbClientConfiguration`; the watcher deliberately
does not attempt server-side workarounds for a client-side cache.
:::

(watcher-security)=

### Watcher security model

The watcher treats the input, output and archive directories as *data
only* — they may be writable by less-privileged users, but code must never
live in or be executed from them (a "Harvard architecture"). To enforce this,
the watcher validates its configuration at startup and refuses to run
(exiting with code 9, *invalid configuration*) if any of these conditions is
violated:

* Any of the input, output or archive directories overlaps a Python
  interpreter path — `sys.executable`, `sys.path`, the virtual environment,
  the site-packages directories, or any directory on `$PATH`. This prevents
  an attacker who can write to a data directory from modifying the interpreter
  or the code that runs.
* `OCR_JSON_SETTINGS` names a file that lives inside a data directory, or that
  is group- or world-writable. Keep the settings file outside the data
  directories and restrict it to owner-only write access (e.g. `chmod 600`).
* `OCR_JSON_SETTINGS` specifies a plugin (a `.py` path) located inside a data
  directory.

* The output or archive directory is the input directory or a subdirectory of
  it. Because the input directory is watched recursively, OCRmyPDF output (and
  archived originals) written there would be detected as new input and
  reprocessed endlessly. Keep the output and archive directories outside the
  input directory.

At runtime the watcher also refuses to follow symlinks or process non-regular
files (such as fifos or devices) in the input directory, and refuses to write
output onto a destination occupied by a non-regular file.

### Watched folders with Docker

The watcher service is included in the OCRmyPDF Docker image. To run it:

:::{code} bash
docker run \
    --volume <path to files to convert>:/input \
    --volume <path to store results>:/output \
    --volume <path to store processed originals>:/processed \
    --env OCR_OUTPUT_STRUCTURE=YEAR_MONTH \
    --env OCR_ON_SUCCESS_ARCHIVE=1 \
    --env OCR_DESKEW=1 \
    --env PYTHONUNBUFFERED=1 \
    --interactive --tty --entrypoint python3 \
    jbarlow83/ocrmypdf \
    -m ocrmypdf.watcher
:::

:::{note}
The image runs as the non-root `app` user (uid 1000) by default, so it
may not be able to write to the `/output` and `/processed` volumes unless
you add a `--user` argument. The correct value depends on whether you use
rootful Docker, rootless Docker, or Podman -- see
{ref}`Bind-mounted volumes <docker-volumes>` for details.
:::

This service will watch for a file that matches `/input/\*.pdf`, convert
it to a OCRed PDF in `/output/`, and move the processed original to
`/processed`. The parameters to this image are:

:::{list-table} Watcher Docker Parameters
:header-rows: 1

* - Parameter
  - Description
* - `--volume <path to files to convert>:/input`
  - Files placed in this location will be OCRed
* - `--volume <path to store results>:/output`
  - This is where OCRed files will be stored
* - `--volume <path to store processed originals>:/processed`
  - Archive processed originals here
* - `--env OCR_OUTPUT_STRUCTURE=YEAR_MONTH`
  - Define environment variable `OCR_OUTPUT_STRUCTURE` to lay out output
    (and archived) files as `FLAT` (default), `YEAR_MONTH`
    (`{destination}/{year}/{month}/{filename}`), or `HIERARCHY` (mirrors
    the input directory tree). Replaces the deprecated
    `OCR_OUTPUT_DIRECTORY_YEAR_MONTH=1`.
* - `--env OCR_ON_CONFLICT=SUFFIX`
  - Define environment variable `OCR_ON_CONFLICT` to control what happens
    when a destination file already exists: `SUFFIX` (default, appends
    " (1)", " (2)", ...), `SKIP`, or `OVERWRITE`
* - `--env OCR_ON_SUCCESS_ARCHIVE=1`
  - Define environment variable `OCR_ON_SUCCESS_ARCHIVE` to move processed originals
* - `--env OCR_DESKEW=1`
  - Define environment variable `OCR_DESKEW` to apply deskew to crooked input PDFs
* - `--env PYTHONBUFFERED=1`
  - This will force `STDOUT` to be unbuffered and allow you to see messages in docker logs
* - `--env OCR_LOGLEVEL='DEBUG'`
  - Level of log messages
* - `--env OCR_JSON_SETTINGS='{"languages": ["deu", "eng"], "rotate_pages": true}'`
  - A JSON string specifying any other fields of `ocrmypdf.OcrOptions`
:::

This service uses native operating system filesystem notifications to detect
changes. On some environments, such as filesystems shared on a slow network,
these notifications may be unreliable; set `OCR_USE_POLLING=1` to fall back to
polling in that case.

A configuration manager such as Docker Compose could be used to ensure
that the service is always available.

:::{literalinclude} ../examples/docker-compose.example.yml
---
caption: examples/docker-compose.example.yml
---
:::

### Caveats

-   `watchmedo` may not work properly on a networked file system,
    depending on the capabilities of the file system client and server.
-   This simple recipe does not filter for the type of file system
    event, so file copies, deletes and moves, and directory operations,
    will all be sent to ocrmypdf, producing errors in several cases.
    Disable your watched folder if you are doing anything other than
    copying files to it.
-   If the source and destination directory are the same, watchmedo may
    create an infinite loop.
-   On BSD, FreeBSD and older versions of macOS, you may need to
    increase the number of file descriptors to monitor more files, using
    `ulimit -n 1024` to watch a folder of up to 1024 files.

macOS Automator
---------------

You can use the Automator app with macOS, to create a Workflow or Quick
Action. Use a *Run Shell Script* action in your workflow. In the context
of Automator, the `PATH` may be set differently your Terminal\'s `PATH`;
you may need to explicitly set the PATH to include `ocrmypdf`. The
following example may serve as a starting point:

![](images/macos-workflow.png)

You may customize the command sent to ocrmypdf.
