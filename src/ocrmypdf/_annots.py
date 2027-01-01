# SPDX-FileCopyrightText: 2024 James R. Barlow
# SPDX-FileCopyrightText: 2026 linhongyu510
# SPDX-FileCopyrightText: 2027 medricz
# SPDX-License-Identifier: MPL-2.0

"""OCRmyPDF PDF annotation cleanup."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from itertools import chain

from pikepdf import (
    Array,
    Dictionary,
    Name,
    NamePath,
    NameTree,
    Object,
    ObjectSet,
    Page,
    Pdf,
)

log = logging.getLogger(__name__)

#: The document's named-destination tree.
NAMES_DESTS = NamePath.Names.Dests

#: The named destination an annotation's GoTo action points at.
ACTION_DESTINATION = NamePath.A.D

#: The type of an annotation's action, such as /GoTo or /GoToR.
ACTION_TYPE = NamePath.A.S


def remove_broken_goto_annotations(pdf: Pdf) -> bool:
    """Remove broken goto annotations from a PDF.

    If a PDF contains a GoTo Action that points to a named destination that does not
    exist, Ghostscript PDF/A conversion will fail. In any event, a named destination
    that is not defined is not useful.

    Args:
        pdf: Opened PDF file.

    Returns:
        bool: True if the file was modified, False if not.
    """
    modified = False

    # Check if there are any named destinations. A NamePath lookup returns None
    # if any step is missing or is not a dictionary, so one guard covers a file
    # with no /Names, no /Dests, or garbage at either.
    dests = pdf.Root.get(NAMES_DESTS)
    if not isinstance(dests, Dictionary):
        return modified
    nametree = NameTree(dests)

    # Create a set of all named destinations
    names = set(k for k in nametree.keys())
    catalog_dests = pdf.Root.get(Name.Dests)

    for n, page in enumerate(pdf.pages):
        for annot in page.obj.get_list(Name.Annots, []):
            if not isinstance(annot, Dictionary):
                continue
            destination = annot.get(ACTION_DESTINATION)
            if destination is None:
                continue
            # /D may hold either a named destination or an explicit destination
            # array such as [page /XYZ left top zoom] (ISO 32000-1, 12.3.2.3).
            # An explicit destination references its target page directly and
            # never appears in the name tree, so there is nothing to validate.
            if isinstance(destination, Array):
                continue
            # The destination of a remote or embedded go-to action is in another
            # file, so this file's destinations say nothing about it.
            if annot.get(ACTION_TYPE) in (Name.GoToR, Name.GoToE):
                continue
            # Name objects resolve in the catalog /Dests dictionary, while
            # strings resolve in /Names/Dests (ISO 32000-1, 12.3.2.4).
            if isinstance(destination, Name):
                found = (
                    isinstance(catalog_dests, Dictionary)
                    and destination in catalog_dests
                )
            else:
                found = str(destination) in names
            if not found:
                # If there is no corresponding named destination, remove the
                # annotation. Having no destination set is still valid and just
                # makes the link non-functional.
                log.warning(
                    f"Disabling a hyperlink annotation on page {n + 1} to a "
                    "non-existent named destination "
                    f"{destination}."
                )
                del annot[Name.A][Name.D]
                modified = True

    return modified


def link_annotations(page: Page) -> list[Dictionary]:
    """Return the Link annotations (hyperlinks) of a page."""
    return [
        annot
        for annot in page.obj.get_list(Name.Annots, [])
        if isinstance(annot, Dictionary) and annot.get(Name.Subtype) == Name.Link
    ]


def _outline_items(pdf: Pdf) -> Iterator[Dictionary]:
    """Yield the bookmarks of a PDF, in no particular order."""
    seen = ObjectSet()
    pending = [pdf.Root.get(NamePath.Outlines.First)]
    while pending:
        item = pending.pop()
        if isinstance(item, Dictionary) and seen.add(item):
            yield item
            pending += [item.get(Name.Next), item.get(Name.First)]


def _local_destinations(pdf: Pdf) -> Iterator[Object | None]:
    """Yield everything in a PDF that may be a destination in the same PDF."""
    links = (link for page in pdf.pages for link in link_annotations(page))
    for item in chain(links, _outline_items(pdf)):
        yield item.get(Name.Dest)
        if item.get(ACTION_TYPE) == Name.GoTo:
            yield item.get(ACTION_DESTINATION)
    open_action = pdf.Root.get(Name.OpenAction)
    if isinstance(open_action, Dictionary):
        if open_action.get(Name.S) == Name.GoTo:
            yield open_action.get(Name.D)
    else:
        yield open_action
    # Named destinations are arrays or dictionaries with the array in /D
    named: list[Object | None] = []
    if isinstance(tree := pdf.Root.get(NAMES_DESTS), Dictionary):
        named += NameTree(tree).values()
    if isinstance(catalog_dests := pdf.Root.get(Name.Dests), Dictionary):
        named += catalog_dests.values()
    for dest in named:
        yield dest.get(Name.D) if isinstance(dest, Dictionary) else dest


def destinations_by_page(pdf: Pdf) -> dict[tuple[int, int], list[Array]]:
    """Index explicit local destinations by their target page, once per PDF.

    They are used by links, bookmarks, named destinations and /OpenAction.
    """
    targets: dict[tuple[int, int], list[Array]] = {}
    seen = ObjectSet()
    for dest in _local_destinations(pdf):
        # A shared destination array must be transformed only once.
        if (
            isinstance(dest, Array)
            and len(dest) >= 2
            and isinstance(dest[0], Dictionary)
            and seen.add(dest)
        ):
            targets.setdefault(dest[0].objgen, []).append(dest)
    return targets


def _map_destination(
    dest: Array, map_point: Callable[[float, float], tuple[float, float]], rotation: int
) -> None:
    """Move a destination with the content on the page it points to."""
    if dest[1] == Name.XYZ and len(dest) == 5:
        # Null means keep the viewer's current position on that axis.
        # A quarter turn exchanges which axis is unspecified. Leave zoom alone.
        left, top = dest[2], dest[3]
        x, y = map_point(
            0 if left is None else float(left), 0 if top is None else float(top)
        )
        if rotation % 180:
            left, top = top, left
        dest[2:4] = [None if left is None else x, None if top is None else y]
    elif dest[1] == Name.FitR and len(dest) == 6:
        xa, ya = map_point(float(dest[2]), float(dest[3]))
        xb, yb = map_point(float(dest[4]), float(dest[5]))
        dest[2:6] = [min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb)]
    elif len(dest) == 3 and dest[1] in (Name.FitH, Name.FitBH):
        # A quarter turn makes a horizontal line vertical, even for a null top.
        if dest[2] is not None:
            x, y = map_point(0, float(dest[2]))
            dest[2] = x if rotation % 180 else y
        if rotation % 180:
            dest[1] = Name.FitV if dest[1] == Name.FitH else Name.FitBV
    elif len(dest) == 3 and dest[1] in (Name.FitV, Name.FitBV):
        if dest[2] is not None:
            x, y = map_point(float(dest[2]), 0)
            dest[2] = y if rotation % 180 else x
        if rotation % 180:
            dest[1] = Name.FitH if dest[1] == Name.FitV else Name.FitBH


def page_point_mapper(
    mediabox: tuple[float, float, float, float],
    rotation: int,
    new_size: tuple[float, float],
) -> Callable[[float, float], tuple[float, float]]:
    """Map points on a page to the page that shows it rotated and rasterized.

    The rasterized page has its MediaBox at the origin and shows the old page
    as it was displayed, turned clockwise by *rotation* degrees, scaled to
    *new_size*.
    """
    x0, y0, x1, y1 = mediabox
    width, height = x1 - x0, y1 - y0
    rotation %= 360
    rotated_size = (height, width) if rotation in (90, 270) else (width, height)
    sx = new_size[0] / rotated_size[0] if rotated_size[0] else 1.0
    sy = new_size[1] / rotated_size[1] if rotated_size[1] else 1.0

    def map_point(x: float, y: float) -> tuple[float, float]:
        x, y = x - x0, y - y0
        if rotation == 90:
            x, y = y, width - x
        elif rotation == 180:
            x, y = width - x, height - y
        elif rotation == 270:
            x, y = height - y, x
        return x * sx, y * sy

    return map_point


def transfer_link_annotations(
    links: list[Dictionary],
    page: Page,
    *,
    destinations: list[Array],
    old_mediabox: tuple[float, float, float, float],
    rotation: int,
) -> None:
    """Put Link annotations on a page that replaced their page with an image.

    The rasterized page has its own coordinate system, so the /Rect and
    /QuadPoints of each link are mapped onto it. The raster already shows
    whatever the link looked like, so the link's own border and appearance
    stream are removed to keep them from being drawn a second time, perhaps
    misaligned; what remains is a clickable area. The annotations keep their
    object numbers. Incoming links can be on any page, including one skipped
    by --pages. Their targets move with this page, not the page with the link.
    The targets of bookmarks and named destinations move in the same way.

    Args:
        links: Link annotations of the old page.
        page: The page that replaced it, whose MediaBox is at the origin.
        destinations: Explicit destinations on this page.
        old_mediabox: MediaBox of the old page.
        rotation: Clockwise rotation in degrees from the old page's default
            user space to the new page.
    """
    new_mediabox = [float(v) for v in page.mediabox]
    map_point = page_point_mapper(
        old_mediabox,
        rotation,
        (new_mediabox[2] - new_mediabox[0], new_mediabox[3] - new_mediabox[1]),
    )
    for dest in destinations:
        try:
            _map_destination(dest, map_point, rotation)
        except (TypeError, ValueError):
            continue  # Leave malformed destination coordinates alone.

    kept = []
    for link in links:
        rect = link.get_list(Name.Rect)
        if rect is None or len(rect) != 4:
            continue
        try:
            coords = [float(v) for v in rect]
        except (TypeError, ValueError):
            continue
        xa, ya = map_point(coords[0], coords[1])
        xb, yb = map_point(coords[2], coords[3])
        link[Name.Rect] = Array([min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb)])
        quadpoints = link.get_list(Name.QuadPoints)
        if quadpoints is not None:
            try:
                qp = [float(v) for v in quadpoints]
            except (TypeError, ValueError):
                del link[Name.QuadPoints]
            else:
                mapped: list[float] = []
                for i in range(0, len(qp) - 1, 2):
                    mapped.extend(map_point(qp[i], qp[i + 1]))
                link[Name.QuadPoints] = Array(mapped)
        for key in (Name.AP, Name.AS, Name.BS):
            if key in link:
                del link[key]
        link[Name.Border] = Array([0, 0, 0])
        kept.append(link)
    if kept:
        page.obj[Name.Annots] = Array(kept)
