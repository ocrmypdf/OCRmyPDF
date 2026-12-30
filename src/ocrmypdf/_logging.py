# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Logging support classes."""

from __future__ import annotations

import logging

from rich.console import Console
from rich.logging import RichHandler


class PageNumberFilter(logging.Filter):
    """Insert PDF page number that emitted log message to log record."""

    def filter(self, record):
        pageno = getattr(record, 'pageno', None)
        if isinstance(pageno, int):
            record.pageno = f'{pageno:5d} '
        elif pageno is None:
            record.pageno = ''
        return True


class RichLoggingHandler(RichHandler):
    """Rich log handler that shows only the message.

    The source file and line of each message is hidden unless ``show_path``
    is set; ``configure_logging`` sets it in verbose mode.
    """

    def __init__(self, console: Console, **kwargs):
        kwargs.setdefault('show_path', False)
        super().__init__(
            console=console, show_level=False, show_time=False, markup=False, **kwargs
        )

    @property
    def show_path(self) -> bool:
        """Whether each message is followed by its source file and line."""
        return self._log_render.show_path

    @show_path.setter
    def show_path(self, value: bool) -> None:
        self._log_render.show_path = value
