# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

from ocrmypdf._iotarget import IOKind, IOTarget
from ocrmypdf._options import OcrOptions


def test_dash_is_stdin_as_source():
    target = IOTarget.source('-')
    assert target.kind is IOKind.STDIN
    assert target.is_stdio
    assert not target.is_path
    assert str(target) == 'stdin'


def test_dash_is_stdout_as_destination():
    target = IOTarget.destination('-')
    assert target.kind is IOKind.STDOUT
    assert target.is_stdio
    assert str(target) == 'stdout'


@pytest.mark.parametrize('value', ['out.pdf', Path('out.pdf'), b'out.pdf'])
def test_path_spellings(value):
    target = IOTarget.destination(value)
    assert target.kind is IOKind.PATH
    assert target.is_path
    assert target.path == Path('out.pdf')
    assert str(target) == 'out.pdf'


def test_path_object_named_dash_is_a_path():
    # Only the string '-' is the stdio sentinel; Path('-') names a file.
    target = IOTarget.destination(Path('-'))
    assert target.kind is IOKind.PATH
    assert target.path == Path('-')


@pytest.mark.parametrize(
    'value', ['/dev/stdout', Path('/dev/stdout'), '/dev/fd/1', '/proc/self/fd/1']
)
def test_dev_stdout_is_stdout_as_destination(value):
    assert IOTarget.destination(value) == IOTarget.destination('-')


def test_stream():
    buf = io.BytesIO()
    target = IOTarget.destination(buf)
    assert target.kind is IOKind.STREAM
    assert target.is_stream
    assert target.stream is buf
    assert str(target) == 'stream'


def test_not_a_target():
    with pytest.raises(TypeError):
        IOTarget.source(42)  # type: ignore[arg-type]


def test_stdin_and_stdout_are_different_targets():
    assert not IOTarget.source('-').same_target(IOTarget.destination('-'))


def test_stdout_twice_is_the_same_target():
    assert IOTarget.destination('-').same_target(IOTarget.destination('-'))


def test_same_path_spelled_differently(tmp_path):
    a = IOTarget.destination(tmp_path / 'out.txt')
    b = IOTarget.destination(os.fspath(tmp_path / 'sub' / '..' / 'out.txt'))
    assert a.same_target(b)


def test_hard_linked_paths_are_the_same_target(tmp_path):
    # A sidecar hard-linked to the input would overwrite it, so the
    # different names must still be recognised as the same file.
    original = tmp_path / 'in.pdf'
    original.write_bytes(b'%PDF')
    link = tmp_path / 'sidecar.txt'
    try:
        os.link(original, link)
    except OSError:
        pytest.skip('hard links not supported here')
    assert IOTarget.destination(link).same_target(IOTarget.source(original))


def test_different_paths(tmp_path):
    a = IOTarget.destination(tmp_path / 'a.txt')
    b = IOTarget.destination(tmp_path / 'b.txt')
    assert not a.same_target(b)


def test_streams_compare_by_identity():
    buf = io.BytesIO()
    assert IOTarget.destination(buf).same_target(IOTarget.destination(buf))
    assert not IOTarget.destination(buf).same_target(IOTarget.destination(io.BytesIO()))


def test_path_and_stream_differ(tmp_path):
    assert not IOTarget.destination(tmp_path / 'a').same_target(
        IOTarget.destination(io.BytesIO())
    )


def test_options_targets():
    opts = OcrOptions(input_file='-', output_file='out.pdf', sidecar='-')
    assert opts.input_target.kind is IOKind.STDIN
    assert opts.output_target.kind is IOKind.PATH
    assert opts.sidecar_target is not None
    assert opts.sidecar_target.kind is IOKind.STDOUT
    # The public fields keep the values they were given.
    assert opts.input_file == '-'
    assert opts.sidecar == '-'


def test_options_no_sidecar():
    opts = OcrOptions(input_file='in.pdf', output_file='out.pdf')
    assert opts.sidecar_target is None
