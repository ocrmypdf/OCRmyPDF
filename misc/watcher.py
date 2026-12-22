#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MIT

"""Deprecated location of the OCRmyPDF watcher.

The watcher is now part of the ocrmypdf package. Run it with
``python -m ocrmypdf.watcher``. This file remains so that deployments that run
it by name keep working, and will be removed in a future release.
"""

from __future__ import annotations

import warnings

if __name__ == '__main__':
    warnings.warn(
        "misc/watcher.py is deprecated and will be removed in a future release; "
        "run `python -m ocrmypdf.watcher` instead",
        FutureWarning,
        stacklevel=1,
    )

    from ocrmypdf.watcher import run

    run()
