# SPDX-FileCopyrightText: 2024 James R. Barlow
# SPDX-FileCopyrightText: 2026 Jonas Walti
# SPDX-FileCopyrightText: 2026 linhongyu510
# SPDX-FileCopyrightText: 2027 medricz
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import pytest
from pikepdf import Array, Dictionary, Name, NameTree, Pdf, String

from ocrmypdf._annots import destinations_by_page, remove_broken_goto_annotations


def test_remove_broken_goto_annotations(resources):
    with Pdf.open(resources / 'link.pdf') as pdf:
        assert not remove_broken_goto_annotations(pdf), "File should not be modified"

        # Construct Dests nametree
        nt = NameTree.new(pdf)
        names = pdf.Root[Name.Names] = pdf.make_indirect(Dictionary())
        names[Name.Dests] = nt.obj
        # Create a broken named destination
        nt['Invalid'] = pdf.make_indirect(Dictionary())
        # Create a valid named destination
        nt['Valid'] = Array([pdf.pages[0].obj, Name.XYZ, 0, 0, 0])

        pdf.pages[0].Annots[0].A.D = 'Missing'
        pdf.pages[1].Annots[0].A.D = 'Valid'

        assert remove_broken_goto_annotations(pdf), "File should be modified"

        assert Name.D not in pdf.pages[0].Annots[0].A
        assert Name.D in pdf.pages[1].Annots[0].A


@pytest.fixture
def trivial(resources):
    """A one page PDF we can decorate with (broken) annotations."""
    with Pdf.open(resources / 'trivial.pdf') as pdf:
        yield pdf


def add_named_destinations(pdf: Pdf) -> None:
    """Give the PDF a valid, but empty, name tree of destinations."""
    nt = NameTree.new(pdf)
    names = pdf.Root[Name.Names] = pdf.make_indirect(Dictionary())
    names[Name.Dests] = nt.obj


def link_annot(pdf: Pdf, **kwargs) -> Dictionary:
    return pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=[0, 0, 10, 10], **kwargs)
    )


def test_no_names_in_root(trivial):
    """A PDF with no name tree at all has no named destinations to break."""
    assert Name.Names not in trivial.Root
    assert remove_broken_goto_annotations(trivial) is False


def test_names_without_dests(trivial):
    """A name tree that contains no destinations (only, say, EmbeddedFiles)."""
    trivial.Root[Name.Names] = trivial.make_indirect(
        Dictionary(EmbeddedFiles=trivial.make_indirect(Dictionary(Names=Array())))
    )
    assert remove_broken_goto_annotations(trivial) is False


@pytest.mark.parametrize(
    'dests',
    [Array([]), String('not a dictionary'), 42],
    ids=['array', 'string', 'integer'],
)
def test_dests_is_not_a_dictionary(trivial, dests):
    """Malformed /Dests must be ignored rather than crash the name tree reader."""
    trivial.Root[Name.Names] = trivial.make_indirect(Dictionary(Dests=dests))
    trivial.pages[0].Annots = Array(
        [link_annot(trivial, A=Dictionary(S=Name.GoTo, D=String('Missing')))]
    )
    assert remove_broken_goto_annotations(trivial) is False
    assert Name.D in trivial.pages[0].Annots[0].A, "annotation must be untouched"


def test_page_without_annots(trivial):
    add_named_destinations(trivial)
    assert Name.Annots not in trivial.pages[0]
    assert remove_broken_goto_annotations(trivial) is False


def test_annot_is_not_a_dictionary(trivial):
    """/Annots may contain junk; skip anything that is not an annotation."""
    add_named_destinations(trivial)
    trivial.pages[0].Annots = Array([42, String('junk'), Array([])])
    assert remove_broken_goto_annotations(trivial) is False
    assert len(trivial.pages[0].Annots) == 3


@pytest.mark.parametrize(
    'annots',
    [42, Name.Junk, Dictionary(A=Dictionary(D=String('Missing')))],
    ids=['integer', 'name', 'dictionary'],
)
def test_annots_is_not_an_array(trivial, annots):
    """A malformed /Annots that is not an array holds no annotations."""
    add_named_destinations(trivial)
    trivial.pages[0].Annots = annots
    assert remove_broken_goto_annotations(trivial) is False


def test_annot_without_action_or_destination(trivial):
    add_named_destinations(trivial)
    trivial.pages[0].Annots = Array(
        [
            link_annot(trivial),  # no /A at all
            link_annot(trivial, A=Dictionary(S=Name.URI, URI=String('https://x/'))),
        ]
    )
    assert remove_broken_goto_annotations(trivial) is False
    assert Name.A not in trivial.pages[0].Annots[0]
    assert Name.URI in trivial.pages[0].Annots[1].A


def test_broken_destination_is_disabled(trivial, caplog):
    """The one case that does modify the file: /D naming a missing destination."""
    add_named_destinations(trivial)
    annot = link_annot(trivial, A=Dictionary(S=Name.GoTo, D=String('Missing')))
    trivial.pages[0].Annots = Array([annot])

    assert remove_broken_goto_annotations(trivial) is True
    assert Name.D not in trivial.pages[0].Annots[0].A
    assert Name.A in trivial.pages[0].Annots[0], "only /D is removed"
    assert 'non-existent named destination' in caplog.text
    assert 'page 1' in caplog.text


def test_catalog_destination_is_kept_alongside_name_tree(trivial):
    """A name object refers to the catalog /Dests dictionary, unlike a string."""
    add_named_destinations(trivial)
    trivial.Root.Dests = Dictionary(Chapter=Array([trivial.pages[0].obj, Name.Fit]))
    link = link_annot(trivial, A=Dictionary(S=Name.GoTo, D=Name.Chapter))
    broken = link_annot(trivial, A=Dictionary(S=Name.GoTo, D=String('Chapter')))
    trivial.pages[0].Annots = Array([link, broken])

    assert remove_broken_goto_annotations(trivial) is True
    assert link.A[Name.D] == Name.Chapter
    assert Name.D not in broken.A


def test_explicit_destination_array_is_kept(trivial):
    """/D may be an explicit destination array rather than a named destination.

    An explicit destination refers to its target page directly, so it is never
    present in the name tree and must not be treated as a broken name.
    """
    add_named_destinations(trivial)
    destination = Array([trivial.pages[0].obj, Name.XYZ, 0, 792, 0])
    annot = link_annot(trivial, A=Dictionary(S=Name.GoTo, D=destination))
    trivial.pages[0].Annots = Array([annot])

    assert remove_broken_goto_annotations(trivial) is False
    assert Name.D in trivial.pages[0].Annots[0].A


@pytest.mark.parametrize('action', [Name.GoToR, Name.GoToE])
def test_destination_in_another_file_is_kept(trivial, caplog, action):
    """A named destination in another file is not in this file's name tree."""
    add_named_destinations(trivial)
    annot = link_annot(
        trivial, A=Dictionary(S=action, F=String('part2.pdf'), D=String('chapter.3'))
    )
    trivial.pages[0].Annots = Array([annot])

    assert remove_broken_goto_annotations(trivial) is False
    assert str(trivial.pages[0].Annots[0].A.D) == 'chapter.3'
    assert 'non-existent named destination' not in caplog.text


def _annot_named(pdf: Pdf, label: str) -> Dictionary:
    for annot in pdf.pages[0].Annots:
        if str(annot.get(Name.Contents, '')) == label:
            return annot
    raise AssertionError(f'no annotation named {label}')


def test_explicit_destination_file_is_kept(resources, caplog):
    """A real file with an explicit /D array must keep the link and the name tree.

    One name-tree entry is the same indirect object as the link action, so
    deleting /D from the annotation would damage the name tree as well.
    """
    with Pdf.open(resources / 'explicit-dest-repro.pdf') as pdf:
        explicit = _annot_named(pdf, 'explicit')
        named = _annot_named(pdf, 'named')
        uri = _annot_named(pdf, 'uri')
        shared = NameTree(pdf.Root.Names.Dests)['SharedAction']

        assert isinstance(explicit.A.D, Array)
        assert explicit.A.objgen == shared.objgen

        assert remove_broken_goto_annotations(pdf) is False

        assert isinstance(explicit.A.D, Array)
        assert Name.D in shared
        assert explicit.A.objgen == shared.objgen
        assert str(named.A.D) == 'PageTwo'
        assert Name.URI in uri.A
        assert 'non-existent named destination' not in caplog.text


def test_destinations_by_page_with_malformed_bookmarks(trivial):
    """Bookmarks may refer to each other in a cycle or have no usable target."""
    page = trivial.pages[0].obj
    first = trivial.make_indirect(Dictionary(Dest=Array([page, Name.XYZ, 1, 2, 0])))
    second = trivial.make_indirect(Dictionary(Dest=String('missing'), Next=first))
    first.Next = second
    second.First = Array([])
    trivial.Root.Outlines = Dictionary(First=first)
    trivial.Root.OpenAction = Dictionary(S=Name.Named, N=Name.LastPage)

    assert destinations_by_page(trivial) == {page.objgen: [first.Dest]}
