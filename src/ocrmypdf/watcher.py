# SPDX-FileCopyrightText: 2019 Ian Alexander <https://github.com/ianalexander>
# SPDX-FileCopyrightText: 2020 James R Barlow <https://github.com/jbarlow83>
# SPDX-License-Identifier: MIT

"""Watch a directory for new PDFs and OCR them.

Run with ``python -m ocrmypdf.watcher``. Needs the ``watcher`` extra:
``pip install ocrmypdf[watcher]``.
"""

from __future__ import annotations

import datetime as dt
import errno
import fnmatch
import json
import logging
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

try:
    import cyclopts
    from dotenv import load_dotenv
    from watchfiles import Change, DefaultFilter, watch
except ImportError as e:
    raise ImportError(
        "The OCRmyPDF watcher needs extra packages. Install them with "
        "`pip install ocrmypdf[watcher]`."
    ) from e

import ocrmypdf
from ocrmypdf._watcher_security import (
    WatcherConfigError,
    assert_data_dirs_isolated,
    assert_no_watch_loop,
    assert_plugins_safe,
    assert_settings_file_safe,
    is_safe_regular_file,
    is_safe_write_target,
    resolve_critical_paths,
)
from ocrmypdf._watcher_settle import SettleChecker, SettledFile

# pylint: disable=logging-format-interpolation
app = cyclopts.App(name="ocrmypdf-watcher")

log = logging.getLogger('ocrmypdf-watcher')


class LoggingLevelEnum(StrEnum):
    """Enum for logging levels."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class OutputStructure(StrEnum):
    """Enum for the directory layout of the output and archive directories."""

    FLAT = "FLAT"
    YEAR_MONTH = "YEAR_MONTH"
    HIERARCHY = "HIERARCHY"


class ConflictPolicy(StrEnum):
    """Enum for what to do when a destination file already exists."""

    SKIP = "SKIP"
    OVERWRITE = "OVERWRITE"
    SUFFIX = "SUFFIX"


# Illegal in a Windows/SMB filename; a superset of what POSIX forbids.
_ILLEGAL_FILENAME_CHARS = frozenset('<>:"/\\|?*')

# Windows refuses these names whatever the extension.
_RESERVED_DEVICE_NAMES = frozenset(
    ['CON', 'PRN', 'AUX', 'NUL']
    + [f'COM{n}' for n in range(1, 10)]
    + [f'LPT{n}' for n in range(1, 10)]
)


def sanitize_filename_component(name: str) -> str:
    """Rewrite one path component so it can be created on any common filesystem.

    The output side is often a more restrictive filesystem than the input side --
    an SMB share, say -- so characters that are merely unusual on POSIX are
    replaced rather than passed through and left to fail at write time.
    """
    cleaned = ''.join(
        '_' if ch in _ILLEGAL_FILENAME_CHARS or ord(ch) < 32 else ch for ch in name
    )
    # Windows silently drops trailing dots and spaces, so the name we asked for
    # would not be the name on disk.
    cleaned = cleaned.rstrip('. ')
    if cleaned.partition('.')[0].upper() in _RESERVED_DEVICE_NAMES:
        cleaned = f'_{cleaned}'
    return cleaned or '_'


def get_output_path(
    root: Path,
    input_dir: Path,
    file_path: Path,
    structure: OutputStructure,
    *,
    force_pdf: bool = True,
) -> Path:
    """Build the destination path for ``file_path`` under ``root``.

    Every component is sanitized. ``force_pdf`` is for the output directory,
    where the result is always a PDF; the archive keeps the original suffix.
    This never creates directories -- the caller does that, after the
    destination has passed the safety check.
    """
    parts: list[str] = []
    if structure == OutputStructure.YEAR_MONTH:
        today = dt.datetime.today()
        parts = [str(today.year), f'{today.month:02d}']
    elif structure == OutputStructure.HIERARCHY:
        relative = os.path.relpath(file_path.parent, input_dir)
        parts = [p for p in Path(relative).parts if p not in ('.', '..')]

    # Sanitize before touching the suffix: an unsanitized name may contain
    # characters (':' above all) that Path parses as something other than a name.
    name = sanitize_filename_component(file_path.name)
    if force_pdf:
        name = Path(name).with_suffix('.pdf').name
    return root.joinpath(*(sanitize_filename_component(p) for p in parts), name)


def apply_conflict_policy(path: Path, policy: ConflictPolicy) -> Path | None:
    """Resolve a destination that may already be occupied.

    Returns the path to write to, or None if the file must be left alone.
    """
    if not path.exists():
        return path
    if policy == ConflictPolicy.OVERWRITE:
        return path
    if policy == ConflictPolicy.SKIP:
        return None
    # SUFFIX: the numbering Windows Explorer and macOS Finder both produce.
    counter = 1
    while True:
        candidate = path.with_name(f'{path.stem} ({counter}){path.suffix}')
        if not candidate.exists():
            return candidate
        counter += 1


def add_new_file(
    checker: SettleChecker,
    file_path: Path,
    *,
    input_dir: Path,
    output_dir: Path,
    output_structure: OutputStructure,
    on_conflict: ConflictPolicy,
) -> None:
    """Hand a new file to the settle checker, unless it will not be processed."""
    if not is_safe_regular_file(file_path, input_dir):
        log.warning(f'Ignoring {file_path}: not a regular file within {input_dir}')
        return
    # A file that will be skipped should not cost the wait
    output = get_output_path(output_dir, input_dir, file_path, output_structure)
    if apply_conflict_policy(output, on_conflict) is None:
        log.info(f'Skipping {file_path}: output {output} already exists')
        return
    checker.add(file_path)


def execute_ocrmypdf(
    *,
    settled: SettledFile,
    input_dir: Path,
    archive_dir: Path,
    output_dir: Path,
    ocrmypdf_kwargs: dict[str, Any],
    on_success_delete: bool,
    on_success_archive: bool,
    output_structure: OutputStructure,
    on_conflict: ConflictPolicy,
):
    """OCR one file from the input directory, then delete or archive it."""
    file_path = settled.path
    # Re-check right before use to shrink the TOCTOU window: reject symlinks and
    # non-regular files, and anything that resolves outside the watched tree.
    if not is_safe_regular_file(file_path, input_dir):
        log.warning(f'Ignoring {file_path}: not a regular file within {input_dir}')
        return

    log.info("-" * 20)

    intended_output = get_output_path(
        output_dir, input_dir, file_path, output_structure
    )
    output_path = apply_conflict_policy(intended_output, on_conflict)
    if output_path is None:
        log.info(f'Skipping {file_path}: output {intended_output} already exists')
        return

    if not is_safe_write_target(output_path, output_dir):
        log.error(
            f'Refusing to write output to {output_path}: destination is occupied '
            f'by a non-regular file or escapes {output_dir}'
        )
        return
    output_path.parent.mkdir(parents=True, exist_ok=True)
    log.info(f'Attempting to OCRmyPDF to: {output_path}')

    log.debug(
        f'OCRmyPDF input_file={file_path} output_file={output_path} '
        f'kwargs: {ocrmypdf_kwargs}'
    )
    exit_code = ocrmypdf.ocr(
        ocrmypdf.OcrOptions(
            input_file=file_path,
            output_file=output_path,
            **ocrmypdf_kwargs,
        )
    )
    if exit_code == 0:
        if (on_success_delete or on_success_archive) and settled.cut_off:
            log.warning(f'OCR is done. Keeping {file_path}, because it is cut off')
        elif (on_success_delete or on_success_archive) and settled.has_changed():
            log.warning(
                f'OCR is done. Keeping {file_path}, because it changed during OCR '
                'and the output may be out of date'
            )
        elif on_success_delete:
            log.info(f'OCR is done. Deleting: {file_path}')
            file_path.unlink()
        elif on_success_archive:
            # Same structure and same conflict policy as the output directory.
            intended_archive = get_output_path(
                archive_dir,
                input_dir,
                file_path,
                output_structure,
                force_pdf=False,
            )
            archive_path = apply_conflict_policy(intended_archive, on_conflict)
            if archive_path is None:
                log.info(
                    f'Not archiving {file_path}: {intended_archive} already '
                    f'exists; leaving the original in {input_dir}'
                )
                return
            if not is_safe_write_target(archive_path, archive_dir):
                log.error(
                    f'Refusing to archive to {archive_path}: destination is '
                    f'occupied by a non-regular file or escapes {archive_dir}'
                )
                return
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            log.info(f'OCR is done. Archiving {file_path.name} to {archive_path}')
            shutil.move(file_path, archive_path)
        else:
            log.info('OCR is done')
    else:
        log.error(
            f'OCRmyPDF finished with exit code {int(exit_code)} '
            f'({ocrmypdf.ExitCode(exit_code).name}). Keeping: {file_path}'
        )


def ocrmypdf_kwargs(json_settings: dict[str, Any], deskew: bool | None) -> dict:
    """Merge OCR_DESKEW into the OCR_JSON_SETTINGS arguments for ocrmypdf.ocr.

    OCR_DESKEW overrides the JSON settings only if it is set, so that
    "deskew" in the JSON settings is not silently turned off.
    """
    if deskew is None:
        return dict(json_settings)
    return json_settings | {'deskew': deskew}


def is_settings_file(ocr_json_settings: str) -> bool:
    """Return True if OCR_JSON_SETTINGS names a file, rather than being JSON."""
    try:
        return Path(ocr_json_settings).exists()
    except OSError as e:
        # Before Python 3.14, Path.exists() raises if the string is longer than a
        # filename can be. JSON settings can be that long; a path cannot.
        if e.errno == errno.ENAMETOOLONG:
            return False
        raise


class PdfFilter(DefaultFilter):
    """Only surface newly created files whose name matches a watched pattern."""

    def __init__(self, patterns):  # noqa: D107
        super().__init__()
        self._patterns = tuple(patterns)

    def __call__(self, change: Change, path: str) -> bool:  # noqa: D102
        if change is not Change.added:
            return False
        if not super().__call__(change, path):
            return False
        name = Path(path).name
        return any(fnmatch.fnmatch(name, pattern) for pattern in self._patterns)


@contextmanager
def log_errors(path: Path | str) -> Iterator[None]:
    """Log any error while processing a file, and carry on.

    A watched folder is unattended, so no single bad file may take the watcher
    down with it.
    """
    try:
        yield
    except Exception:  # noqa: BLE001
        log.exception(f"Error while processing {path}, continuing")


@app.default
def main(
    input_dir: Annotated[
        Path,
        cyclopts.Parameter(
            env_var='OCR_INPUT_DIRECTORY',
        ),
    ] = Path('/input'),
    output_dir: Annotated[
        Path,
        cyclopts.Parameter(
            env_var='OCR_OUTPUT_DIRECTORY',
        ),
    ] = Path('/output'),
    archive_dir: Annotated[
        Path,
        cyclopts.Parameter(
            env_var='OCR_ARCHIVE_DIRECTORY',
        ),
    ] = Path('/processed'),
    *,
    output_structure: Annotated[
        OutputStructure | None,
        cyclopts.Parameter(
            env_var='OCR_OUTPUT_STRUCTURE',
            help='Layout of the output and archive directories: FLAT, YEAR_MONTH '
            '(a YYYY/MM subdirectory), or HIERARCHY (mirror the input directory '
            'tree)',
        ),
    ] = None,
    on_conflict: Annotated[
        ConflictPolicy,
        cyclopts.Parameter(
            env_var='OCR_ON_CONFLICT',
            help='What to do when the destination file already exists: SKIP, '
            'OVERWRITE, or SUFFIX (write "name (1).pdf" instead)',
        ),
    ] = ConflictPolicy.SUFFIX,
    output_dir_year_month: Annotated[
        bool,
        cyclopts.Parameter(
            env_var='OCR_OUTPUT_DIRECTORY_YEAR_MONTH',
            help='(deprecated) Create a subdirectory in the output directory for '
            'each year/month; use --output-structure YEAR_MONTH instead',
        ),
    ] = False,
    on_success_delete: Annotated[
        bool,
        cyclopts.Parameter(
            env_var='OCR_ON_SUCCESS_DELETE',
            help='Delete the input file after successful OCR',
        ),
    ] = False,
    on_success_archive: Annotated[
        bool,
        cyclopts.Parameter(
            env_var='OCR_ON_SUCCESS_ARCHIVE',
            help='Archive the input file after successful OCR',
        ),
    ] = False,
    deskew: Annotated[
        bool | None,
        cyclopts.Parameter(
            env_var='OCR_DESKEW',
            help='Deskew the input file before OCR. If set, overrides "deskew" '
            'in OCR_JSON_SETTINGS',
        ),
    ] = None,
    ocr_json_settings: Annotated[
        str | None,
        cyclopts.Parameter(
            env_var='OCR_JSON_SETTINGS',
            help='JSON settings to pass to OCRmyPDF (JSON string or file path)',
        ),
    ] = None,
    poll_new_file_seconds: Annotated[
        int,
        cyclopts.Parameter(
            env_var='OCR_POLL_NEW_FILE_SECONDS',
            help='Seconds between looks at new files, and before an incomplete '
            'file is checked again. The latter wait doubles after each check',
        ),
    ] = 1,
    settle_seconds: Annotated[
        int,
        cyclopts.Parameter(
            env_var='OCR_SETTLE_SECONDS',
            help='Seconds that a new file must stay unchanged before it is opened',
        ),
    ] = 5,
    use_polling: Annotated[
        bool,
        cyclopts.Parameter(
            env_var='OCR_USE_POLLING',
            help='Use polling instead of filesystem events',
        ),
    ] = False,
    retries_loading_file: Annotated[
        int,
        cyclopts.Parameter(
            env_var='OCR_RETRIES_LOADING_FILE',
            help='Number of times to check an incomplete file again before '
            'processing what can be read of it',
        ),
    ] = 5,
    loglevel: Annotated[
        LoggingLevelEnum,
        cyclopts.Parameter(
            env_var='OCR_LOGLEVEL',
            help='Logging level',
        ),
    ] = LoggingLevelEnum.INFO,
    patterns: Annotated[
        str,
        cyclopts.Parameter(
            env_var='OCR_PATTERNS',
            help='File patterns to watch',
        ),
    ] = '*.pdf,*.PDF',
):
    """Watch a directory for new PDFs and OCR them."""
    ocrmypdf.configure_logging(
        verbosity=(
            ocrmypdf.Verbosity.default
            if loglevel != LoggingLevelEnum.DEBUG
            else ocrmypdf.Verbosity.debug
        ),
        manage_root_logger=True,
    )
    log.setLevel(loglevel.value)

    # Resolve the legacy boolean into the structure enum. Logging is configured
    # by now, so the deprecation notice reaches the ordinary startup log.
    if output_structure is None:
        if output_dir_year_month:
            log.warning(
                "OCR_OUTPUT_DIRECTORY_YEAR_MONTH is deprecated; use "
                "OCR_OUTPUT_STRUCTURE=YEAR_MONTH instead"
            )
            output_structure = OutputStructure.YEAR_MONTH
        else:
            output_structure = OutputStructure.FLAT
    elif output_dir_year_month:
        log.warning(
            "OCR_OUTPUT_DIRECTORY_YEAR_MONTH is deprecated and is ignored "
            "because OCR_OUTPUT_STRUCTURE is set"
        )

    log.info(
        f"Starting OCRmyPDF watcher with config:\n"
        f"Input Directory: {input_dir}\n"
        f"Output Directory: {output_dir}\n"
        f"Output Structure: {output_structure.value}\n"
        f"Archive Directory: {archive_dir}"
    )
    log.info(
        f"INPUT_DIRECTORY: {input_dir}\n"
        f"OUTPUT_DIRECTORY: {output_dir}\n"
        f"ARCHIVE_DIRECTORY: {archive_dir}\n"
        f"OUTPUT_STRUCTURE: {output_structure.value}\n"
        f"ON_CONFLICT: {on_conflict.value}\n"
        f"ON_SUCCESS_DELETE: {on_success_delete}\n"
        f"ON_SUCCESS_ARCHIVE: {on_success_archive}\n"
        f"DESKEW: {deskew}\n"
        f"ARGS: {ocr_json_settings}\n"
        f"POLL_NEW_FILE_SECONDS: {poll_new_file_seconds}\n"
        f"SETTLE_SECONDS: {settle_seconds}\n"
        f"RETRIES_LOADING_FILE: {retries_loading_file}\n"
        f"USE_POLLING: {use_polling}\n"
        f"LOGLEVEL: {loglevel.value}"
    )

    data_dirs = [input_dir, output_dir, archive_dir]
    try:
        # Harvard architecture: the attacker-writable data directories must be
        # completely separate from the interpreter, virtual environment and $PATH,
        # so a less-privileged user cannot inject code that we would execute.
        assert_data_dirs_isolated(
            {'input': input_dir, 'output': output_dir, 'archive': archive_dir},
            resolve_critical_paths(),
        )

        # The input directory is watched recursively, so output/archive must not
        # live under it or OCR output would be reprocessed forever.
        assert_no_watch_loop(input_dir, output_dir, archive_dir)

        if ocr_json_settings and is_settings_file(ocr_json_settings):
            settings_path = Path(ocr_json_settings)
            assert_settings_file_safe(settings_path, data_dirs)
            # As bytes, so that json detects UTF-8 or UTF-16. As text, Windows
            # would decode the file with the ANSI code page.
            json_settings = json.loads(settings_path.read_bytes())
        else:
            json_settings = json.loads(ocr_json_settings or '{}')

        if 'input_file' in json_settings or 'output_file' in json_settings:
            raise WatcherConfigError(
                'OCR_JSON_SETTINGS (--ocr-json-settings) may not specify '
                'input/output file'
            )

        plugins = json_settings.get('plugins') or []
        if isinstance(plugins, (str, Path)):
            plugins = [plugins]
        assert_plugins_safe(plugins, data_dirs)
    except WatcherConfigError as e:
        log.error(str(e))
        sys.exit(e.exit_code)

    settings: dict[str, Any] = {
        'input_dir': input_dir,
        'archive_dir': archive_dir,
        'output_dir': output_dir,
        'ocrmypdf_kwargs': ocrmypdf_kwargs(json_settings, deskew),
        'on_success_delete': on_success_delete,
        'on_success_archive': on_success_archive,
        'output_structure': output_structure,
        'on_conflict': on_conflict,
    }

    checker = SettleChecker(
        settle_seconds=settle_seconds,
        retry_seconds=poll_new_file_seconds,
        retries=retries_loading_file,
    )
    is_new_pdf = PdfFilter(patterns.split(','))
    if loglevel != LoggingLevelEnum.DEBUG:
        # It reports every batch of changes, including those we ignore
        logging.getLogger('watchfiles').setLevel(logging.WARNING)

    print(f"Watching {input_dir} for new PDFs. Press Ctrl+C to exit.")
    try:
        # The filter is applied here, not by watch(), which does not return while
        # all changes are filtered out. A file that is being written would then
        # hold up the files that are ready.
        for changes in watch(
            input_dir,
            watch_filter=None,
            force_polling=use_polling,
            recursive=True,
            rust_timeout=max(100, poll_new_file_seconds * 1000),
            yield_on_timeout=True,
        ):
            for change, path in changes:
                if not is_new_pdf(change, path):
                    continue
                with log_errors(path):
                    add_new_file(
                        checker,
                        Path(path),
                        input_dir=input_dir,
                        output_dir=output_dir,
                        output_structure=output_structure,
                        on_conflict=on_conflict,
                    )
            while (settled := checker.next_ready()) is not None:
                with log_errors(settled.path):
                    execute_ocrmypdf(settled=settled, **settings)
    except KeyboardInterrupt:
        pass


def run() -> None:
    """Run the watcher from the command line."""
    # ``load_dotenv`` reads ``.env`` from the current working directory, and
    # must run before cyclopts reads the environment. The startup check in
    # ``main`` guarantees the data directories are disjoint from the code zone
    # (which includes the working directory), so ``.env`` remains trusted.
    load_dotenv()
    app()


if __name__ == "__main__":
    run()
