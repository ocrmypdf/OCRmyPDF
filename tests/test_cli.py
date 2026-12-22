# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Tests for command line argument handling."""

from __future__ import annotations

import pytest

from ocrmypdf.cli import get_options_and_plugins, get_parser

from .conftest import check_ocrmypdf


def test_argsfile(resources, outdir, outpdf):
    path_argsfile = outdir / 'test_argsfile.txt'
    with path_argsfile.open('w') as argsfile:
        print(
            '--title',
            'ArgsFile Test',
            '--author',
            'Test Cases',
            '--plugin',
            'tests/plugins/tesseract_noop.py',
            sep='\n',
            end='\n',
            file=argsfile,
        )
    check_ocrmypdf(resources / 'graph.pdf', outpdf, '@' + str(path_argsfile))


def test_reusing_parser_keeps_languages_separate():
    parser = get_parser()
    first = parser.parse_args(['-l', 'eng+fra', '-l', 'spa', 'a.pdf', 'out.pdf'])
    second = parser.parse_args(['-l', 'deu', 'b.pdf', 'out.pdf'])
    default = parser.parse_args(['c.pdf', 'out.pdf'])

    assert first.languages == ['eng', 'fra', 'spa']
    assert second.languages == ['deu']
    assert default.languages == []


@pytest.mark.parametrize(
    'option',
    [
        '--fast-web-view',
        '--jbig2-threshold',
        '--max-image-mpixels',
        '--rotate-pages-threshold',
        '--tesseract-timeout',
        '--tesseract-non-ocr-timeout',
    ],
)
def test_nan_is_not_a_valid_number_option(option, capsys):
    with pytest.raises(SystemExit) as excinfo:
        get_options_and_plugins(['a.pdf', 'out.pdf', option, 'nan'])
    assert excinfo.value.code == 2
    assert f"argument {option}: 'nan' not in valid range" in capsys.readouterr().err
