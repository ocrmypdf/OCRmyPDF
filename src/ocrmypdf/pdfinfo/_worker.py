# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0
"""PDF page info worker process handling."""

from __future__ import annotations

import atexit
import logging
import threading
from collections.abc import Container
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from pikepdf import Pdf

from ocrmypdf._concurrent import Executor
from ocrmypdf._progressbar import ProgressBar
from ocrmypdf.exceptions import InputFileError
from ocrmypdf.helpers import available_cpu_count, pikepdf_enable_mmap

if TYPE_CHECKING:
    from ocrmypdf.pdfinfo.info import PageInfo
    from ocrmypdf.pdfinfo.layout import PdfMinerState

logger = logging.getLogger()

worker_pdf = None  # pylint: disable=invalid-name

# Holds miner_state, this worker's own PdfMinerState. A PdfMinerState cannot be sent
# to another process, nor can its file be shared with one. Thread-local because an
# executor may substitute threads where processes are not available.
worker_local = threading.local()


def _pdf_pageinfo_sync_init(
    pdf: Pdf | None, infile: Path, pdfminer_loglevel, detailed_analysis: bool
):
    global worker_pdf  # pylint: disable=global-statement,invalid-name
    pikepdf_enable_mmap()

    logging.getLogger('pdfminer').setLevel(pdfminer_loglevel)

    # If the pdf is not opened, open a copy for our worker process to use
    if pdf is None:
        worker_pdf = Pdf.open(infile, conversion_mode='explicit')

        def on_process_close():
            worker_pdf.close()

        # Close when this process exits
        atexit.register(on_process_close)

        if detailed_analysis:
            # Deferred to avoid circular import
            from ocrmypdf.pdfinfo.layout import PdfMinerState

            # Keep this open for the life of the worker, since reopening the file
            # for each page would take quadratic time
            miner_state = PdfMinerState(infile)
            miner_state.__enter__()
            worker_local.miner_state = miner_state
            atexit.register(miner_state.__exit__, None, None, None)


@contextmanager
def _pdf_pageinfo_sync_pdf(thread_pdf: Pdf | None, infile: Path):
    if thread_pdf is not None:
        yield thread_pdf
    elif worker_pdf is not None:
        yield worker_pdf
    else:
        with Pdf.open(infile, conversion_mode='explicit') as pdf:
            yield pdf


@contextmanager
def _pdf_pageinfo_sync_miner(
    thread_miner: PdfMinerState | None, infile: Path, detailed_analysis: bool
):
    if thread_miner is not None or not detailed_analysis:
        yield thread_miner
    elif (miner_state := getattr(worker_local, 'miner_state', None)) is not None:
        yield miner_state
    else:
        from ocrmypdf.pdfinfo.layout import PdfMinerState

        with PdfMinerState(infile) as miner_state:
            yield miner_state


def _pdf_pageinfo_sync(
    pageno: int,
    thread_pdf: Pdf | None,
    infile: Path,
    check_pages: Container[int],
    detailed_analysis: bool,
    miner_state: PdfMinerState | None,
) -> PageInfo:
    # Import here to avoid circular import - info.py imports this module,
    # but PageInfo is defined in info.py
    from ocrmypdf.pdfinfo.info import PageInfo

    with (
        _pdf_pageinfo_sync_pdf(thread_pdf, infile) as pdf,
        _pdf_pageinfo_sync_miner(miner_state, infile, detailed_analysis) as miner,
    ):
        return PageInfo(pdf, pageno, infile, check_pages, detailed_analysis, miner)


def _pdf_pageinfo_concurrent(
    pdf: Pdf,
    executor: Executor,
    max_workers: int | None,
    use_threads: bool,
    infile: Path,
    progbar: bool,
    check_pages: Container[int],
    detailed_analysis: bool = False,
    miner_state: PdfMinerState | None = None,
) -> list[PageInfo | None]:
    pages: list[PageInfo | None] = [None] * len(pdf.pages)

    def update_pageinfo(page: PageInfo, pbar: ProgressBar):
        if not page:
            raise InputFileError("Could read a page in the PDF")
        pages[page.pageno] = page
        pbar.update()

    if max_workers is None:
        max_workers = available_cpu_count()

    total = len(pdf.pages)

    n_workers = min(1 + len(pages) // 4, max_workers)
    if n_workers == 1:
        # If we decided on only one worker, there is no point in using
        # a separate process.
        use_threads = True

    if use_threads and n_workers > 1:
        # If we are using threads, there is no point in using more than one
        # worker thread - they will just fight over the GIL.
        n_workers = 1

    # If we use a thread, we can pass the already-open Pdf for them to use
    # If we use processes, we pass a None which tells the init function to open its
    # own
    initial_pdf = pdf if use_threads else None
    initial_miner = miner_state if use_threads else None

    contexts = (
        (n, initial_pdf, infile, check_pages, detailed_analysis, initial_miner)
        for n in range(total)
    )
    assert n_workers == 1 if use_threads else n_workers >= 1, "Not multithreadable"
    logger.debug(
        f"Gathering info with {n_workers} "
        + ('thread' if use_threads else 'process')
        + " workers"
    )
    executor(
        use_threads=use_threads,
        max_workers=n_workers,
        progress_kwargs=dict(
            total=total, desc="Scanning contents", unit='page', disable=not progbar
        ),
        worker_initializer=partial(
            _pdf_pageinfo_sync_init,
            initial_pdf,
            infile,
            logging.getLogger('pdfminer').level,
            detailed_analysis,
        ),
        task=_pdf_pageinfo_sync,
        task_arguments=contexts,
        task_finished=update_pageinfo,
    )
    return pages
