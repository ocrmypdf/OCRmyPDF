# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Where OCRmyPDF reads its input from and writes its outputs to.

The input file, output file and sidecar options accept a filesystem path, an
open binary stream, or the string ``'-'``, which means standard input for the
input file and standard output for the outputs. :class:`IOTarget` resolves an
option value into one of those kinds once, so that code acting on it does not
compare against the ``'-'`` sentinel itself.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from io import IOBase
from pathlib import Path
from typing import BinaryIO, cast

STDIO_SENTINEL = '-'
"""The option value that selects standard input or standard output."""

STDOUT_PATHS = (Path('/dev/stdout'), Path('/dev/fd/1'), Path('/proc/self/fd/1'))
"""Paths that name standard output.

They follow file descriptor 1, so once :mod:`ocrmypdf._stdoutprotect` has
redirected it, opening one of them reaches standard error instead.
"""


class IOKind(Enum):
    """What an :class:`IOTarget` refers to."""

    PATH = 'path'
    STDIN = 'stdin'
    STDOUT = 'stdout'
    STREAM = 'stream'


@dataclass(frozen=True)
class IOTarget:
    """An input source or output destination: a path, stdin/stdout or a stream.

    Build one with :meth:`source` for the input file, or :meth:`destination`
    for the output file and sidecar; they differ only in which values mean stdio.
    """

    kind: IOKind
    path: Path | None = None
    """The filesystem path, when ``kind`` is :attr:`IOKind.PATH`."""
    stream: BinaryIO | None = None
    """The open binary stream, when ``kind`` is :attr:`IOKind.STREAM`."""

    @classmethod
    def source(cls, value: object) -> IOTarget:
        """Resolve the input file option; ``'-'`` means standard input."""
        return cls._resolve(value, IOKind.STDIN)

    @classmethod
    def destination(cls, value: object) -> IOTarget:
        """Resolve an output option; ``'-'`` or ``/dev/stdout`` is standard output."""
        target = cls._resolve(value, IOKind.STDOUT)
        if target.path in STDOUT_PATHS:
            return cls(IOKind.STDOUT)
        return target

    @classmethod
    def _resolve(cls, value: object, stdio_kind: IOKind) -> IOTarget:
        if isinstance(value, IOTarget):
            return value
        # Only the string '-' is the sentinel: Path('-') names a file.
        if isinstance(value, str) and value == STDIO_SENTINEL:
            return cls(stdio_kind)
        if isinstance(value, str | bytes | os.PathLike):
            return cls(IOKind.PATH, path=Path(os.fsdecode(value)))
        if isinstance(value, IOBase) or any(
            hasattr(value, attr) for attr in ('read', 'write')
        ):
            return cls(IOKind.STREAM, stream=cast(BinaryIO, value))
        raise TypeError(
            f"expected a path, a binary stream or '-', not {type(value).__name__}"
        )

    @property
    def is_path(self) -> bool:
        return self.kind is IOKind.PATH

    @property
    def is_stdio(self) -> bool:
        """True for standard input or standard output."""
        return self.kind in (IOKind.STDIN, IOKind.STDOUT)

    @property
    def is_stream(self) -> bool:
        return self.kind is IOKind.STREAM

    def same_target(self, other: IOTarget) -> bool:
        """Return True if both refer to the same file, stream or standard stream.

        Standard input and standard output are different targets. Paths are
        compared canonically: ``os.path.realpath`` resolves ``.``, ``..`` and
        symlinks while tolerating a path that does not exist yet, and
        ``os.path.normcase`` folds case where the filesystem does. Streams are
        compared by identity.

        This is a guard against accidental misuse, such as naming the input file
        as the sidecar. It does not try to detect every way that two different
        names can be made to reach the same file. Hard links, bind mounts and
        special devices are deliberately not checked.
        """
        if self.kind is not other.kind:
            return False
        if self.kind is IOKind.PATH:
            assert self.path is not None and other.path is not None
            return _canonical(self.path) == _canonical(other.path)
        if self.kind is IOKind.STREAM:
            return self.stream is other.stream
        return True

    def __str__(self) -> str:
        if self.path is not None:
            return str(self.path)
        return self.kind.value


def _canonical(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(path)))
