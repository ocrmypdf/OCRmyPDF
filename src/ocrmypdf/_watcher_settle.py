# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MIT

"""Decide when a file in a watched folder is ready to be processed.

A new file is often still being written when it is noticed, by a scanner or a
copy over a network. It is left alone, and only its size and modification time
are looked at, until they have stayed the same for a while. Then it is opened to
check that it is complete, and if it does not look complete, it is checked again
after increasingly long waits.

Nothing here sleeps, so that a file that is slow to arrive does not hold up
others. The caller polls :meth:`SettleChecker.next_ready`.
"""

from __future__ import annotations

import logging
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pikepdf

log = logging.getLogger('ocrmypdf-watcher')

#: Seconds until the first repeated message about a file that is still changing.
#: The time doubles with every message.
REPORT_INTERVAL = 10.0


@dataclass(frozen=True)
class FileState:
    """What is compared to tell whether a file was written to."""

    size: int
    mtime_ns: int

    @classmethod
    def of(cls, path: Path) -> FileState:
        """Read the state of a file. Raises OSError if it is not a regular file."""
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise NotRegularFileError(path)
        return cls(st.st_size, st.st_mtime_ns)


class NotRegularFileError(OSError):
    """The path is a symbolic link, directory or special file."""


@dataclass(frozen=True)
class SettledFile:
    """A file that is ready to be processed."""

    path: Path
    state: FileState
    cut_off: bool = False
    """The end of the PDF is missing, so pages may be missing too."""

    def has_changed(self) -> bool:
        """Check if the file was changed or removed after it settled."""
        try:
            return FileState.of(self.path) != self.state
        except OSError:
            return True


@dataclass
class _PendingFile:
    path: Path
    state: FileState
    next_check: float
    next_report: float
    report_interval: float = REPORT_INTERVAL
    failed_checks: int = 0
    dormant: bool = False
    """Not worth checking again unless the file changes."""


def format_size(size: int) -> str:
    """Format a file size for a log message."""
    if size < 1000:
        return f'{size} bytes'
    if size < 1_000_000:
        return f'{size / 1000:.1f} kB'
    return f'{size / 1_000_000:.1f} MB'


def is_cut_off(path: Path) -> bool:
    """Return True if the startxref entry that ends every PDF is missing."""
    with path.open('rb') as f:
        # qpdf also looks for it in the last 1054 bytes
        f.seek(max(0, path.stat().st_size - 1054))
        return b'startxref' not in f.read()


class SettleChecker:
    """Holds new files back until they are fully written.

    Args:
        settle_seconds: How long a file must stay unchanged before it is opened.
        retry_seconds: How long to wait before checking a file that looks
            incomplete again. The wait doubles after each check.
        retries: How many times to check such a file again. The last check
            accepts a damaged file if it can be repaired.
        clock: Returns the current time in seconds.
    """

    def __init__(
        self,
        settle_seconds: float,
        retry_seconds: float,
        retries: int,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._settle_seconds = settle_seconds
        self._retry_seconds = retry_seconds
        self._retries = retries
        self._clock = clock
        self._pending: dict[Path, _PendingFile] = {}

    def add(self, path: Path) -> None:
        """Start to watch a new file. Does nothing if it is already watched."""
        if path in self._pending:
            return
        try:
            state = FileState.of(path)
        except OSError as e:
            log.info(f'Ignoring {path}: it cannot be read ({e})')
            return
        now = self._clock()
        self._pending[path] = _PendingFile(
            path,
            state,
            next_check=now + self._settle_seconds,
            next_report=now + REPORT_INTERVAL,
        )
        log.info(
            f'New file: {path} ({format_size(state.size)}). Waiting until it has '
            f'not changed for {self._settle_seconds:g} seconds'
        )

    def next_ready(self) -> SettledFile | None:
        """Return a file that is ready, and forget it, or None if there is none."""
        for file in list(self._pending.values()):
            settled = self._check(file)
            if settled is not None:
                del self._pending[file.path]
                return settled
        return None

    def _check(self, file: _PendingFile) -> SettledFile | None:
        now = self._clock()
        try:
            state = FileState.of(file.path)
        except FileNotFoundError:
            log.info(f'{file.path} was removed before it was processed')
            del self._pending[file.path]
            return None
        except NotRegularFileError:
            log.warning(f'Ignoring {file.path}: it is no longer a regular file')
            del self._pending[file.path]
            return None
        except OSError as e:
            # Network shares can fail for a moment
            self._report(file, now, f'{file.path} cannot be read right now ({e})')
            file.next_check = now + self._settle_seconds
            return None

        if state != file.state:
            self._note_change(file, state, now)
            return None
        if file.dormant or now < file.next_check:
            return None
        if state.size == 0:
            log.info(f'{file.path} is empty. Waiting for something to be written to it')
            file.dormant = True
            return None
        return self._check_complete(file, now)

    def _note_change(self, file: _PendingFile, state: FileState, now: float) -> None:
        message = (
            f'{file.path} is still being written '
            f'({format_size(state.size)}, was {format_size(file.state.size)}). '
            f'Waiting until it has not changed for {self._settle_seconds:g} seconds'
        )
        if file.dormant or file.failed_checks:
            # The last message said something else, so correct it at once
            file.next_report = now
        self._report(file, now, message)
        file.state = state
        file.next_check = now + self._settle_seconds
        file.failed_checks = 0
        file.dormant = False

    def _report(self, file: _PendingFile, now: float, message: str) -> None:
        """Log a message that could be repeated often, at increasing intervals."""
        if now < file.next_report:
            log.debug(message)
            return
        log.info(message)
        file.next_report = now + file.report_interval
        file.report_interval *= 2

    def _check_complete(self, file: _PendingFile, now: float) -> SettledFile | None:
        """Open a file that has stopped changing."""
        path = file.path
        # pikepdf can repair and open a file whose end is not written yet, so
        # allow that only when the file has had every chance to be completed.
        last_try = file.failed_checks >= self._retries
        try:
            with pikepdf.open(
                path, conversion_mode='explicit', attempt_recovery=last_try
            ) as pdf:
                pages = len(pdf.pages)
            cut_off = last_try and is_cut_off(path)
        except pikepdf.PasswordError as e:
            # Waiting cannot produce the password
            log.error(f'File {path} is password protected, skipping')
            log.debug('Exception was', exc_info=e)
            del self._pending[path]
            return None
        except (pikepdf.PdfError, OSError) as e:
            log.debug('Exception was', exc_info=e)
            if last_try:
                log.warning(
                    f'Gave up on {path}: it has stopped changing, but is not a '
                    'readable PDF. It will be checked again if it changes'
                )
                file.dormant = True
                return None
            wait = self._retry_seconds * 2**file.failed_checks
            file.failed_checks += 1
            file.next_check = now + wait
            log.info(
                f'{path} has stopped changing, but looks incomplete or damaged. '
                f'Checking again in {wait:g} seconds '
                f'(retry {file.failed_checks} of {self._retries})'
            )
            return None

        settled = SettledFile(path, file.state, cut_off)
        if settled.has_changed():
            return None  # the next check finds out how
        if cut_off:
            log.warning(
                f'{path} is cut off, so the output may lack pages. '
                'Processing what can be read; the original will be kept'
            )
        elif last_try and self._retries:
            log.info(f'{path} is damaged, but can be repaired. Processing it')
        else:
            count = '1 page' if pages == 1 else f'{pages} pages'
            log.info(f'{path} is complete ({count}). Processing it')
        return settled
