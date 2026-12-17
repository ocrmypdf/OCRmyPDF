# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Judge whether text, from OCR or an existing text layer, is plausible.

Prototype. Signals turn each token into evidence; :class:`Evidence`
accumulates it and rules with a credible interval, at any scale from one line
to a whole document.
"""

from __future__ import annotations

from ocrmypdf._plausibility._evidence import (
    JEFFREYS,
    UNIFORM,
    BetaPrior,
    Classification,
    Estimate,
    Evidence,
    Ruling,
    Verdict,
)

__all__ = [
    'JEFFREYS',
    'UNIFORM',
    'BetaPrior',
    'Classification',
    'Estimate',
    'Evidence',
    'Ruling',
    'Verdict',
]
