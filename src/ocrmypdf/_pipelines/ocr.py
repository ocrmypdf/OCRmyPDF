# SPDX-FileCopyrightText: 2019-2023 James R. Barlow
# SPDX-FileCopyrightText: 2019 Martin Wind
# SPDX-License-Identifier: MPL-2.0

"""Implements the concurrent and page synchronous parts of the pipeline."""

from __future__ import annotations

import logging
import logging.handlers
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from tempfile import mkdtemp

import PIL

from ocrmypdf._concurrent import Executor
from ocrmypdf._graft import OcrGrafter
from ocrmypdf._jobcontext import PageContext, PdfContext
from ocrmypdf._options import OcrOptions
from ocrmypdf._pipeline import (
    OcrEngineOutput,
    copy_final,
    merge_sidecars,
    ocr_engine_direct,
    ocr_engine_hocr,
    ocr_engine_textonly_pdf,
    prepare_raster_source,
    triage,
    validate_pdfinfo_options,
    why_skip_ocr,
)
from ocrmypdf._pipelines._common import (
    PageResult,
    cli_exception_handler,
    do_get_pdfinfo,
    manage_debug_log_handler,
    manage_work_folder,
    postprocess,
    process_page,
    report_output_pdf,
    set_thread_pageno,
    setup_pipeline,
    worker_init,
)
from ocrmypdf._plausibility import Evidence
from ocrmypdf._plausibility import _pipeline as plausibility
from ocrmypdf._plugin_manager import OcrmypdfPluginManager, plugin_lock
from ocrmypdf._progressbar import ProgressBar
from ocrmypdf._sidecar import (
    PageOutcome,
    PageStatus,
    read_outcome,
    write_json_sidecar,
)
from ocrmypdf._validation import (
    check_requested_output_file,
    create_input_file,
)
from ocrmypdf.exceptions import ExitCode
from ocrmypdf.helpers import available_cpu_count

log = logging.getLogger(__name__)


def _image_to_ocr_text(
    page_context: PageContext, ocr_image_out: Path
) -> OcrEngineOutput:
    """Run OCR engine on image to create OCR PDF and text file."""
    options = page_context.options
    pdf_renderer = options.pdf_renderer

    # fpdf2 is the default renderer (auto resolves to fpdf2)
    if pdf_renderer in ('auto', 'fpdf2'):
        # Use generate_ocr() if the engine supports it, otherwise use hOCR path
        ocr_engine = page_context.plugin_manager.get_ocr_engine(options=options)
        if ocr_engine and ocr_engine.supports_generate_ocr():
            return ocr_engine_direct(ocr_image_out, page_context)
        return ocr_engine_hocr(ocr_image_out, page_context)
    elif pdf_renderer == 'sandwich':
        return ocr_engine_textonly_pdf(ocr_image_out, page_context)
    raise NotImplementedError(f"pdf_renderer {pdf_renderer}")


def _exec_page_sync(page_context: PageContext) -> PageResult:
    """Execute a pipeline for a single page synchronously."""
    set_thread_pageno(page_context.pageno + 1)

    skip = why_skip_ocr(page_context)
    if skip is not None:
        return PageResult(pageno=page_context.pageno, outcome=skip)

    images = process_page(page_context)
    engine_output = _image_to_ocr_text(page_context, images.ocr_image)
    outcome = read_outcome(engine_output.text)
    if page_context.options.ocr_engine == 'none':
        outcome = PageOutcome(PageStatus.skipped, 'OCR is turned off')
    return PageResult(
        pageno=page_context.pageno,
        pdf_page_from_image=images.pdf_page_from_image,
        ocr=engine_output.ocr,
        text=engine_output.text,
        orientation_correction=images.orientation_correction,
        ocr_tree=engine_output.ocr_tree,
        plausibility=_page_plausibility(page_context, engine_output),
        outcome=outcome,
    )


def _page_plausibility(
    page_context: PageContext, engine_output: OcrEngineOutput
) -> Evidence | None:
    """Evidence on whether the page's OCR is plausible text, if it can be had."""
    options = page_context.options
    if options.ocr_engine == 'none':
        return None
    engine = page_context.plugin_manager.get_ocr_engine(options=options)
    return plausibility.page_evidence(
        engine_output, options.languages, engine.confidence_profile()
    )


def exec_concurrent(context: PdfContext, executor: Executor) -> Sequence[str]:
    """Execute the OCR pipeline concurrently."""
    options = context.options
    jobs = options.jobs or available_cpu_count()
    max_workers = min(len(context.pdfinfo), jobs)
    if max_workers > 1:
        log.info("Starting processing with %d workers concurrently", max_workers)

    if options.ocr_engine != 'none':
        # Build any missing language models here, once, before workers need them
        engine = context.plugin_manager.get_ocr_engine(options=options)
        plausibility.scorer_for(tuple(options.languages), engine.confidence_profile())

    sidecars: list[Path | None] = [None] * len(context.pdfinfo)
    outcomes: list[PageOutcome | None] = [None] * len(context.pdfinfo)
    page_plausibility: dict[int, Evidence] = {}
    ocrgraft = OcrGrafter(context)

    def update_page(result: PageResult, pbar: ProgressBar):
        """After OCR is complete for a page, update the PDF."""
        try:
            set_thread_pageno(result.pageno + 1)
            sidecars[result.pageno] = result.text
            outcomes[result.pageno] = result.outcome
            if result.plausibility is not None:
                page_plausibility[result.pageno] = result.plausibility
            pbar.update(0.5)
            ocrgraft.graft_page(
                pageno=result.pageno,
                image=result.pdf_page_from_image,
                ocr_output=result.ocr,
                ocr_tree=result.ocr_tree,
                autorotate_correction=result.orientation_correction,
            )
            pbar.update(0.5)
        finally:
            set_thread_pageno(None)

    executor(
        use_threads=options.use_threads,
        max_workers=max_workers,
        progress_kwargs=dict(
            total=len(context.pdfinfo),
            desc='OCR' if options.ocr_engine != 'none' else 'Image processing',
            unit='page',
            disable=not options.progress_bar,
        ),
        worker_initializer=partial(worker_init, PIL.Image.MAX_IMAGE_PIXELS),
        task=_exec_page_sync,
        task_arguments=context.get_page_context_args(),
        task_finished=update_page,
    )
    plausibility.report(page_plausibility)

    # Output sidecar text
    if options.sidecar:
        if options.sidecar_format == 'json':
            text = write_json_sidecar(sidecars, outcomes, context)
        else:
            text = merge_sidecars(sidecars, context)
        # Copy text file to destination
        copy_final(text, options.sidecar)

    # Merge layers to one single pdf
    pdf = ocrgraft.finalize()

    messages: Sequence[str] = []
    if options.output_type != 'none':
        # PDF/A and metadata
        log.info("Postprocessing...")
        finished = postprocess(pdf, context, executor)
        messages = finished.optimize_messages

        # Copy PDF file to destination
        copy_final(finished.pdf, options.output_target)
    return messages


def _run_pipeline(
    options: OcrOptions,
    plugin_manager: OcrmypdfPluginManager,
) -> ExitCode:
    with (
        # Hold the plugin lock shared for the whole run. Plugin installation
        # takes it exclusively, so this keeps the plugin infrastructure this job
        # reads from being replaced underneath it. Reentrant: callers that
        # entered through the public API already hold it.
        plugin_lock.shared(),
        manage_work_folder(
            work_folder=Path(mkdtemp(prefix="ocrmypdf.io.")),
            retain=options.keep_temporary_files,
            print_location=options.keep_temporary_files,
        ) as work_folder,
        manage_debug_log_handler(options=options, work_folder=work_folder),
    ):
        executor = setup_pipeline(options, plugin_manager)
        check_requested_output_file(options)
        input_file = create_input_file(options, work_folder)
        start_input_file = input_file.path

        # Triage image or pdf
        origin_pdf = triage(
            input_file.original_name,
            start_input_file,
            work_folder / 'origin.pdf',
            options,
        )

        # Gather pdfinfo and create context
        pdfinfo = do_get_pdfinfo(origin_pdf, executor, options)
        context = PdfContext(options, work_folder, origin_pdf, pdfinfo, plugin_manager)

        # Validate options are okay for this pdf
        validate_pdfinfo_options(context)
        prepare_raster_source(context)

        # Execute the pipeline
        optimize_messages = exec_concurrent(context, executor)

        exitcode = report_output_pdf(
            options, start_input_file, optimize_messages, plugin_manager=plugin_manager
        )
        return exitcode


def run_pipeline_cli(
    options: OcrOptions,
    *,
    plugin_manager: OcrmypdfPluginManager,
) -> ExitCode:
    """Run the OCR pipeline with command line exception handling.

    Args:
        options: The parsed OCR options.
        plugin_manager: The plugin manager to use. If not provided, one will be
            created.
    """
    return cli_exception_handler(_run_pipeline, options, plugin_manager)


def run_pipeline(
    options: OcrOptions,
    *,
    plugin_manager: OcrmypdfPluginManager,
) -> ExitCode:
    """Run the OCR pipeline without command line exception handling.

    Args:
        options: The parsed OCR options.
        plugin_manager: The plugin manager to use. If not provided, one will be
            created.
    """
    return _run_pipeline(options, plugin_manager)
