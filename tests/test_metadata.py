# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2027 Stefan Koch
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import datetime as dt
import logging
import warnings
from pathlib import Path
from shutil import copyfile
from unittest.mock import MagicMock, patch

import pikepdf
import pytest
from pikepdf.models.metadata import decode_pdf_date
from pikepdf.pdfa import validate_written

from ocrmypdf._jobcontext import PdfContext
from ocrmypdf._metadata import (
    _fix_metadata,
    assume_local_time_zone,
    metadata_fixup,
    repair_docinfo_nuls,
)
from ocrmypdf._pipeline import convert_to_pdfa
from ocrmypdf.api import setup_plugin_infrastructure
from ocrmypdf.cli import get_options_and_plugins
from ocrmypdf.exceptions import ExitCode
from ocrmypdf.pdfa import file_claims_pdfa, generate_pdfa_ps
from ocrmypdf.pdfinfo import PdfInfo

from .conftest import check_ocrmypdf, run_ocrmypdf, run_ocrmypdf_api


@pytest.mark.parametrize("output_type", ['pdfa', 'pdf'])
def test_preserve_docinfo(output_type, resources, outpdf):
    output = check_ocrmypdf(
        resources / 'graph.pdf',
        outpdf,
        '--output-type',
        output_type,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with (
        pikepdf.open(resources / 'graph.pdf') as pdf_before,
        pikepdf.open(output) as pdf_after,
    ):
        for key in ('/Title', '/Author'):
            assert pdf_before.docinfo[key] == pdf_after.docinfo[key]
        pdfa_info = file_claims_pdfa(str(output))
        assert pdfa_info['output'] == output_type


def test_repair_docinfo_nuls_undecodable_key(caplog):
    """A DocumentInfo key with bytes that don't decode must not crash.

    Some PDFs use a /Name dictionary key in DocumentInfo whose bytes are not
    valid PDFDocEncoding/UTF-8 (e.g. Latin-1 ``/Saks#e5r``). Older pikepdf
    raised UnicodeDecodeError while iterating such a dictionary. The repair
    must log and continue rather than propagate the exception. See #1540.
    """
    pdf = MagicMock()
    pdf.docinfo.items.side_effect = UnicodeDecodeError(
        'utf-8', b'Saks\xe5r', 4, 5, 'invalid continuation byte'
    )
    # Make isinstance(pdf.docinfo, Dictionary) succeed so we reach the loop.
    with patch('ocrmypdf._metadata.Dictionary', MagicMock):
        result = repair_docinfo_nuls(pdf)
    assert result is False
    assert 'malformed DocumentInfo' in caplog.text


def test_repair_docinfo_nuls_adds_no_docinfo():
    """Ghostscript reports an empty DocumentInfo block as an error in the file."""
    with pikepdf.new() as pdf:
        assert repair_docinfo_nuls(pdf) is False
        assert pikepdf.Name.Info not in pdf.trailer


@pytest.mark.parametrize('conversion_mode', ['explicit', 'implicit'])
def test_repair_docinfo_nuls_removes_nuls(conversion_mode):
    pdf = pikepdf.Pdf.new(conversion_mode=conversion_mode)
    pdf.docinfo[pikepdf.Name.Title] = pikepdf.String(b'Title with nul\x00')
    pdf.docinfo[pikepdf.Name.Author] = pikepdf.String(b'Clean')
    assert repair_docinfo_nuls(pdf) is True
    assert bytes(pdf.docinfo[pikepdf.Name.Title]) == b'Title with nul'
    assert bytes(pdf.docinfo[pikepdf.Name.Author]) == b'Clean'


@pytest.mark.parametrize('conversion_mode', ['explicit', 'implicit'])
@pytest.mark.parametrize('title', ['Annual report', 'Résumé – 履歴書'])
@pytest.mark.parametrize(
    'bom, encoding', [(b'\xfe\xff', 'utf-16-be'), (b'\xff\xfe', 'utf-16-le')]
)
def test_repair_docinfo_nuls_utf16(bom, encoding, title, conversion_mode):
    """The NUL bytes of UTF-16 text are not NUL characters."""
    pdf = pikepdf.Pdf.new(conversion_mode=conversion_mode)
    pdf.docinfo[pikepdf.Name.Title] = pikepdf.String(bom + title.encode(encoding))
    assert repair_docinfo_nuls(pdf) is False
    assert str(pdf.docinfo[pikepdf.Name.Title]) == title

    pdf.docinfo[pikepdf.Name.Title] = pikepdf.String(
        bom + f'{title}\x00'.encode(encoding)
    )
    assert repair_docinfo_nuls(pdf) is True
    assert str(pdf.docinfo[pikepdf.Name.Title]) == title


def test_repair_docinfo_nuls_undecodable_key_real_file(resources):
    """Opening a real file with a Latin-1 DocumentInfo key must not crash."""
    with pikepdf.open(resources / 'docinfo_latin1_key.pdf') as pdf:
        # Should return without raising regardless of pikepdf's decode behavior.
        repair_docinfo_nuls(pdf)


@pytest.mark.parametrize("output_type", ['pdfa', 'pdf'])
def test_override_metadata(output_type, jpeg_scan, outpdf, caplog):
    input_file = jpeg_scan
    german = 'Du siehst den Wald vor lauter Bäumen nicht.'
    chinese = '孔子'

    exitcode = run_ocrmypdf_api(
        input_file,
        outpdf,
        '--title',
        german,
        '--author',
        chinese,
        '--output-type',
        output_type,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    assert exitcode == ExitCode.ok, caplog.text

    with pikepdf.open(input_file) as before, pikepdf.open(outpdf) as after:
        assert after.docinfo.Title == german, after.docinfo
        assert after.docinfo.Author == chinese, after.docinfo
        assert after.docinfo.get('/Keywords', '') == ''

        before_date = decode_pdf_date(str(before.docinfo.CreationDate))
        after_date = decode_pdf_date(str(after.docinfo.CreationDate))
        assert before_date == after_date

        pdfa_info = file_claims_pdfa(outpdf)
        assert pdfa_info['output'] == output_type


@pytest.mark.parametrize('output_type', ['pdfa', 'pdf', 'pdfa-1', 'pdfa-2', 'pdfa-3'])
@pytest.mark.parametrize('field', ['title', 'author', 'subject', 'keywords'])
def test_unset_metadata(output_type, field, resources, outpdf, caplog):
    input_file = resources / 'meta.pdf'

    # magic strings contained in the input pdf metadata
    meta = {
        'title': b'NFY5f7Ft2DWMkxLhXwxvFf7eWR2KeK3vEDcd',
        'author': b'yXaryipxyRk9dVjWjSSaVaNCKeLRgEVzPRMp',
        'subject': b't49vimctvnuH7ZeAjAkv52ACvWFjcnm5MPJr',
        'keywords': b's9EeALwUg7urA7fnnhm5EtUyC54sW2WPUzqh',
    }

    exitcode = run_ocrmypdf_api(
        input_file,
        outpdf,
        f'--{field}',
        '',
        '--output-type',
        output_type,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    assert exitcode == ExitCode.ok, caplog.text

    # We mainly want to ensure that when '' is passed, the corresponding
    # metadata is unset in the output pdf. Since metedata is not compressed,
    # the best way to guarantee the metadata of interest didn't carry
    # forward is to just check to ensure the corresponding magic string
    # isn't contained anywhere in the output pdf. We'll also check to ensure
    # it's in the input pdf and that any values not unset are still in the
    # output pdf.
    with input_file.open('rb') as before, outpdf.open('rb') as after:
        before_data = before.read()
        after_data = after.read()

    for k, v in meta.items():
        assert v in before_data
        if k == field:
            assert v not in after_data
        else:
            assert v in after_data


@pytest.mark.parametrize('field', ['subject', 'keywords'])
def test_unset_subject_and_keywords_xmp(field, resources, outdir):
    # dc:description is the subject; dc:subject is the list of keywords
    input_file = outdir / 'xmp.pdf'
    with pikepdf.open(resources / 'trivial.pdf') as pdf:
        with pdf.open_metadata() as meta:
            meta['dc:description'] = 'A subject'
            meta['dc:subject'] = {'x', 'y'}
            meta['pdf:Keywords'] = 'x, y'
        pdf.save(input_file)
    outpdf = outdir / 'out.pdf'

    check_ocrmypdf(
        input_file,
        outpdf,
        f'--{field}',
        '',
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    with pikepdf.open(outpdf) as pdf:
        meta = pdf.open_metadata()
        if field == 'subject':
            assert 'dc:description' not in meta
            assert meta.get('dc:subject') == {'x', 'y'}
            assert meta.get('pdf:Keywords') == 'x, y'
        else:
            assert meta.get('dc:description') == 'A subject'
            assert 'dc:subject' not in meta
            assert 'pdf:Keywords' not in meta


def test_high_unicode(jpeg_scan, no_outpdf):
    # Ghostscript doesn't support high Unicode, so neither do we, to be
    # safe
    input_file = jpeg_scan
    high_unicode = 'U+1030C is: 𐌌'

    p = run_ocrmypdf(
        input_file,
        no_outpdf,
        '--subject',
        high_unicode,
        '--output-type',
        'pdfa',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    assert p.returncode == ExitCode.bad_args, p.stderr


@pytest.mark.parametrize('ocr_option', ['--skip-text', '--force-ocr'])
@pytest.mark.parametrize('output_type', ['pdf', 'pdfa'])
def test_bookmarks_preserved(output_type, ocr_option, resources, outpdf):
    fitz = pytest.importorskip('fitz')
    input_file = resources / 'toc.pdf'
    before_toc = fitz.Document(str(input_file)).get_toc()

    check_ocrmypdf(
        input_file,
        outpdf,
        ocr_option,
        '--output-type',
        output_type,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    after_toc = fitz.Document(str(outpdf)).get_toc()
    print(before_toc)
    print(after_toc)
    assert before_toc == after_toc


def seconds_between_dates(date1, date2):
    return (date2 - date1).total_seconds()


@pytest.mark.parametrize('infile', ['trivial.pdf', 'jbig2.pdf'])
@pytest.mark.parametrize('output_type', ['pdf', 'pdfa'])
def test_creation_date_preserved(output_type, resources, infile, outpdf):
    input_file = resources / infile

    check_ocrmypdf(
        input_file,
        outpdf,
        '--output-type',
        output_type,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    with pikepdf.open(input_file) as pdf_before, pikepdf.open(outpdf) as pdf_after:
        before = pdf_before.trailer.get('/Info', {})
        after = pdf_after.trailer.get('/Info', {})

        if not before:
            assert after.get('/CreationDate', '') != ''
        else:
            # We expect that the creation date stayed the same
            date_before = decode_pdf_date(str(before['/CreationDate']))
            if date_before.tzinfo is None:
                # A date without a time zone is taken to be local time
                date_before = date_before.astimezone()
            date_after = decode_pdf_date(str(after['/CreationDate']))
            assert seconds_between_dates(date_before, date_after) < 1000

        # We expect that the modified date is quite recent
        date_after = decode_pdf_date(str(after['/ModDate']))
        assert seconds_between_dates(date_after, dt.datetime.now(dt.UTC)) < 1000


@pytest.fixture
def libxmp_file_to_dict():
    try:
        with warnings.catch_warnings():
            # libxmp imports distutils.Version, which is deprecated
            warnings.filterwarnings(
                "ignore",
                category=DeprecationWarning,
                message=r".*distutils Version classes are deprecated.*",
            )
            from libxmp.utils import (
                file_to_dict,  # pylint: disable=import-outside-toplevel
            )
    except Exception:  # pylint: disable=broad-except
        pytest.skip("libxmp not available or libexempi3 not installed")
    return file_to_dict


@pytest.mark.parametrize(
    'test_file,output_type',
    [
        ('graph.pdf', 'pdf'),  # PDF with full metadata
        ('graph.pdf', 'pdfa'),  # PDF/A with full metadata
        ('overlay.pdf', 'pdfa'),  # /Title()
        ('3small.pdf', 'pdfa'),
    ],
)
def test_xml_metadata_preserved(
    libxmp_file_to_dict, test_file, output_type, resources, outpdf
):
    input_file = resources / test_file

    before = libxmp_file_to_dict(str(input_file))

    check_ocrmypdf(
        input_file,
        outpdf,
        '--output-type',
        output_type,
        '--skip-text',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    after = libxmp_file_to_dict(str(outpdf))

    equal_properties = [
        'dc:contributor',
        'dc:coverage',
        'dc:creator',
        'dc:description',
        'dc:format',
        'dc:identifier',
        'dc:language',
        'dc:publisher',
        'dc:relation',
        'dc:rights',
        'dc:source',
        'dc:subject',
        'dc:title',
        'dc:type',
        'pdf:keywords',
    ]
    acquired_properties = ['dc:format']

    # Cleanup messy data structure
    # Top level is key-value mapping of namespaces to keys under namespace,
    # so we put everything in the same namespace
    def unify_namespaces(xmpdict):
        for entries in xmpdict.values():
            yield from entries

    # Now we have a list of (key, value, {infodict}). We don't care about
    # infodict. Just flatten to keys and values
    def keyval_from_tuple(list_of_tuples):
        for k, v, *_ in list_of_tuples:
            yield k, v

    before = dict(keyval_from_tuple(unify_namespaces(before)))
    after = dict(keyval_from_tuple(unify_namespaces(after)))

    for prop in equal_properties:
        if prop in before:
            assert prop in after, f'{prop} dropped from xmp'
            assert before[prop] == after[prop]

        # libxmp presents multivalued entries (e.g. dc:title) as:
        # 'dc:title': '' <- there's a title
        # 'dc:title[1]: 'The Title' <- the actual title
        # 'dc:title[1]/?xml:lang': 'x-default' <- language info
        propidx = f'{prop}[1]'
        if propidx in before:
            assert (
                after.get(propidx) == before[propidx]
                or after.get(prop) == before[propidx]
            )

        if prop in after and prop not in before:
            assert prop in acquired_properties, (
                f"acquired unexpected property {prop} with value "
                f"{after.get(propidx) or after.get(prop)}"
            )


def test_kodak_toc(resources, outpdf):
    check_ocrmypdf(
        resources / 'kcs.pdf',
        outpdf,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )

    with pikepdf.open(outpdf) as p:
        if pikepdf.Name.First in p.Root.Outlines:
            assert isinstance(p.Root.Outlines.First, pikepdf.Dictionary)


def test_metadata_fixup_warning(resources, outdir, caplog):
    options, _pm = get_options_and_plugins(
        ['--output-type', 'pdfa-2', 'graph.pdf', 'out.pdf']
    )

    copyfile(resources / 'graph.pdf', outdir / 'graph.pdf')

    # Use the new setup function instead of get_plugin_manager directly
    plugin_manager = setup_plugin_infrastructure([])
    context = PdfContext(options, outdir, outdir / 'graph.pdf', None, plugin_manager)
    metadata_fixup(
        working_file=outdir / 'graph.pdf', context=context, pdf_save_settings={}
    )
    for record in caplog.records:
        assert record.levelname != 'WARNING', "Unexpected warning"

    # Now add some metadata that will not be copyable
    with pikepdf.open(outdir / 'graph.pdf') as graph:
        with graph.open_metadata() as meta:
            meta['prism2:publicationName'] = 'OCRmyPDF Test'
        graph.save(outdir / 'graph_mod.pdf')

    context = PdfContext(
        options, outdir, outdir / 'graph_mod.pdf', None, plugin_manager
    )
    metadata_fixup(
        working_file=outdir / 'graph.pdf', context=context, pdf_save_settings={}
    )
    assert any(record.levelname == 'WARNING' for record in caplog.records)


XMP_MAGIC = b'W5M0MpCehiHzreSzNTczkc9d'


def test_prevent_gs_invalid_xml(resources, outdir):
    generate_pdfa_ps(outdir / 'pdfa.ps')

    # Inject a string with a trailing nul character into the DocumentInfo
    # dictionary of this PDF, as often occurs in practice.
    with pikepdf.open(resources / 'trivial.pdf') as pdf:
        pdf.Root.DocumentInfo = pikepdf.Dictionary(
            Title=b'String with trailing nul\x00'
        )
        pdf.save(outdir / 'layers.rendered.pdf', fix_metadata_version=False)

    options, _ = get_options_and_plugins(
        args=[
            '-j',
            '1',
            '--output-type',
            'pdfa-2',
            'a.pdf',
            'b.pdf',
        ]
    )
    pdfinfo = PdfInfo(outdir / 'layers.rendered.pdf')

    # Use the new setup function
    plugin_manager = setup_plugin_infrastructure([])
    context = PdfContext(
        options, outdir, outdir / 'layers.rendered.pdf', pdfinfo, plugin_manager
    )

    convert_to_pdfa(
        str(outdir / 'layers.rendered.pdf'), str(outdir / 'pdfa.ps'), context
    )

    contents = (outdir / 'pdfa.pdf').read_bytes()
    # Since the XML may be invalid, we scan instead of actually feeding it
    # to a parser.

    xmp_start = contents.find(XMP_MAGIC)
    xmp_end = contents.rfind(b'<?xpacket end', xmp_start)
    assert 0 < xmp_start < xmp_end
    # Ensure we did not carry the nul forward.
    assert contents.find(b'&#0;', xmp_start, xmp_end) == -1, "found escaped nul"
    assert contents.find(b'\x00', xmp_start, xmp_end) == -1


def test_missing_docinfo(resources, outpdf):
    result = run_ocrmypdf_api(
        resources / 'missing_docinfo.pdf',
        outpdf,
        '-l',
        'eng',
        '--skip-text',
        '--plugin',
        Path('tests/plugins/tesseract_noop.py'),
    )
    assert result == ExitCode.ok


@pytest.mark.parametrize(
    'pdf_date, expected, changed',
    [
        ('D:20160119123847', "D:20160119123847-08'00", True),
        ('20160719123847', "D:20160719123847-07'00", True),
        ("D:20160119123847+05'30'", "D:20160119123847+05'30'", False),
        ('D:20160119123847Z', 'D:20160119123847Z', False),
        ('not a date', 'not a date', False),
        ('', '', False),
    ],
)
def test_assume_local_time_zone(los_angeles_tz, pdf_date, expected, changed):
    result = assume_local_time_zone(pdf_date)
    assert (result.value, result.zone_assumed) == (expected, changed)


@pytest.mark.parametrize('output_type', ['pdf', 'pdfa-1', 'pdfa-2'])
def test_unzoned_creation_date_assumes_local_zone(
    los_angeles_tz, resources, outpdf, caplog, output_type
):
    input_file = resources / 'ccitt.pdf'
    with pikepdf.open(input_file) as pdf:
        assert decode_pdf_date(str(pdf.docinfo.CreationDate)).tzinfo is None

    exitcode = run_ocrmypdf_api(
        input_file,
        outpdf,
        '--output-type',
        output_type,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    assert exitcode == ExitCode.ok, caplog.text

    with pikepdf.open(outpdf) as pdf:
        assert str(pdf.docinfo.CreationDate) == "D:20160119123847-08'00"
        meta = pdf.open_metadata()
        assert meta['xmp:CreateDate'] == '2016-01-19T12:38:47-08:00'

    warnings_ = [
        r
        for r in caplog.records
        if r.levelname == 'WARNING' and 'has no time zone' in r.getMessage()
    ]
    assert len(warnings_) == 1, caplog.text
    message = warnings_[0].getMessage()
    assert 'UTC-08:00' in message
    assert 'TZ=' in message


def test_zoned_creation_date_no_warning(resources, outpdf, caplog):
    exitcode = run_ocrmypdf_api(
        resources / 'graph.pdf',
        outpdf,
        '--output-type',
        'pdf',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    assert exitcode == ExitCode.ok, caplog.text
    assert 'has no time zone' not in caplog.text


@pytest.fixture
def pdf_with_xmp_only_properties(resources, tmp_path) -> Path:
    """A PDF whose XMP has Dublin Core properties with no DocInfo equivalent."""
    path = tmp_path / 'xmp_only.pdf'
    with pikepdf.open(resources / 'trivial.pdf') as pdf:
        with pdf.open_metadata() as meta:
            meta['dc:contributor'] = {'A'}
            meta['dc:subject'] = {'x', 'y'}
            meta['dc:date'] = ['2023-12-25']
            # Not a Dublin Core property, so not permitted in PDF/A
            meta['dc:created'] = 'D:20231225000000'
        pdf.save(path)
    return path


@pytest.mark.parametrize('pdfa_backend', ['ghostscript', 'auto'])
def test_ghostscript_pdfa_keeps_xmp_only_properties(
    pdfa_backend, pdf_with_xmp_only_properties, outpdf, request, caplog
):
    if pdfa_backend == 'auto':
        # Make auto fall back to Ghostscript
        request.getfixturevalue('no_speculative_pdfa')
    with caplog.at_level(logging.DEBUG, logger='ocrmypdf'):
        check_ocrmypdf(
            pdf_with_xmp_only_properties,
            outpdf,
            '--output-type',
            'pdfa',
            '--pdfa-backend',
            pdfa_backend,
            '--skip-text',
            '--plugin',
            'tests/plugins/tesseract_noop.py',
        )
    with pikepdf.open(outpdf) as pdf:
        meta = pdf.open_metadata()
        assert meta.get('dc:contributor') == {'A'}
        assert meta.get('dc:subject') == {'x', 'y'}
        assert meta.get('dc:date') == ['2023-12-25']
        assert 'dc:created' not in meta
    report = validate_written(outpdf, '2b')
    assert report.verdict == 'pass', report.summary()
    not_copied = [
        r.getMessage() for r in caplog.records if 'were not copied' in r.getMessage()
    ]
    assert len(not_copied) == 1, caplog.text
    assert 'created' in not_copied[0]
    for name in ('contributor', 'subject', '}date', 'MetadataDate'):
        assert name not in not_copied[0]


# Ghostscript 10.08 quotes the placeholder title; earlier versions do not
@pytest.mark.parametrize('gs_title', ['Untitled', "'Untitled'"])
def test_fix_metadata_removes_ghostscript_untitled(gs_title):
    with (
        pikepdf.new() as original,
        pikepdf.new() as pdf,
        original.open_metadata() as meta_original,
        pdf.open_metadata(update_docinfo=False) as meta_pdf,
    ):
        meta_pdf['dc:title'] = gs_title
        _fix_metadata(meta_original, meta_pdf)
        assert 'dc:title' not in meta_pdf


@pytest.mark.parametrize('title', ['Untitled', "'Untitled'"])
def test_fix_metadata_keeps_untitled_from_input(title):
    with (
        pikepdf.new() as original,
        pikepdf.new() as pdf,
        original.open_metadata() as meta_original,
        pdf.open_metadata(update_docinfo=False) as meta_pdf,
    ):
        meta_original['dc:title'] = title
        meta_pdf['dc:title'] = title
        _fix_metadata(meta_original, meta_pdf)
        assert meta_pdf['dc:title'] == title


@pytest.mark.parametrize('pdfa_backend', ['ghostscript', 'auto'])
def test_ghostscript_pdfa_adds_no_title(pdfa_backend, resources, outpdf, request):
    if pdfa_backend == 'auto':
        request.getfixturevalue('no_speculative_pdfa')
    with pikepdf.open(resources / 'trivial.pdf') as pdf:
        assert '/Title' not in pdf.docinfo
    check_ocrmypdf(
        resources / 'trivial.pdf',
        outpdf,
        '--output-type',
        'pdfa',
        '--pdfa-backend',
        pdfa_backend,
        '--skip-text',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert '/Title' not in pdf.docinfo
        assert 'dc:title' not in pdf.open_metadata()


_XMP_WHOLE_VALUES = b"""<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="uuid:8f5a1c2e-0000-4000-8000-000000000000"
      xmlns:dc="http://purl.org/dc/elements/1.1/">
   <dc:rights>
    <rdf:Alt>
     <rdf:li xml:lang="x-default">All rights reserved</rdf:li>
     <rdf:li xml:lang="fr-FR">Tous droits r\xc3\xa9serv\xc3\xa9s</rdf:li>
    </rdf:Alt>
   </dc:rights>
   <dc:contributor>
    <rdf:Bag><rdf:li>A</rdf:li><rdf:li>B</rdf:li></rdf:Bag>
   </dc:contributor>
  </rdf:Description>
  <rdf:Description rdf:about="uuid:8f5a1c2e-0000-4000-8000-000000000000"
      xmlns:dc="http://purl.org/dc/elements/1.1/" dc:source="scanner 7"/>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""


@pytest.fixture
def pdf_with_whole_xmp_values(resources, tmp_path) -> Path:
    """XMP in uuid Descriptions, as Acrobat writes, with a multilingual value."""
    path = tmp_path / 'xmp_whole_values.pdf'
    with pikepdf.open(resources / 'trivial.pdf') as pdf:
        pdf.Root.Metadata = pdf.make_stream(
            _XMP_WHOLE_VALUES, Type=pikepdf.Name.Metadata, Subtype=pikepdf.Name.XML
        )
        pdf.save(path)
    return path


def test_ghostscript_pdfa_keeps_whole_xmp_values(
    pdf_with_whole_xmp_values, outpdf, caplog
):
    """Every language of a language alternative survives Ghostscript PDF/A."""
    with caplog.at_level(logging.DEBUG, logger='ocrmypdf'):
        check_ocrmypdf(
            pdf_with_whole_xmp_values,
            outpdf,
            '--output-type',
            'pdfa',
            '--pdfa-backend',
            'ghostscript',
            '--skip-text',
            '--plugin',
            'tests/plugins/tesseract_noop.py',
        )
    with pikepdf.open(outpdf) as pdf:
        xmp = pdf.Root.Metadata.read_bytes().decode('utf-8')
        meta = pdf.open_metadata()
        assert meta.get('dc:rights') == 'All rights reserved'
        assert meta.get('dc:contributor') == {'A', 'B'}
        assert meta.get('dc:source') == 'scanner 7'
    assert 'Tous droits réservés' in xmp
    assert 'fr-FR' in xmp
    report = validate_written(outpdf, '2b')
    assert report.verdict == 'pass', report.summary()
    assert 'were not copied' not in caplog.text


@pytest.fixture
def viewer_settings_pdf(resources, outdir):
    """A PDF with a document language and viewer settings of its own."""
    path = outdir / 'viewer.pdf'
    with pikepdf.open(resources / 'graph.pdf') as pdf:
        pdf.Root.Lang = pikepdf.String('de-DE')
        pdf.Root.PageMode = pikepdf.Name.UseThumbs
        pdf.Root.ViewerPreferences = pdf.make_indirect(
            pikepdf.Dictionary(
                DisplayDocTitle=pdf.make_indirect(True),
                Direction=pdf.make_indirect(pikepdf.Name.R2L),
            )
        )
        pdf.save(path)
    return path


@pytest.mark.parametrize(
    'output_args',
    [
        ('--output-type', 'pdf'),
        ('--output-type', 'pdfa'),
        ('--output-type', 'pdfa', '--pdfa-backend', 'ghostscript'),
    ],
)
def test_viewer_settings_preserved(output_args, viewer_settings_pdf, outpdf):
    check_ocrmypdf(
        viewer_settings_pdf,
        outpdf,
        *output_args,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert pdf.Root.Lang == 'de-DE'
        assert pdf.Root.PageMode == pikepdf.Name.UseThumbs
        assert pdf.Root.ViewerPreferences == pikepdf.Dictionary(
            DisplayDocTitle=True, Direction=pikepdf.Name.R2L
        )


def test_malformed_viewer_settings_keep_pdfa_valid(resources, outdir, outpdf):
    input_file = outdir / 'malformed.pdf'
    with pikepdf.open(resources / 'graph.pdf') as pdf:
        pdf.Root.Lang = pikepdf.Name.de
        pdf.Root.ViewerPreferences = pikepdf.Dictionary(
            DisplayDocTitle=pikepdf.String('true'),
            FitWindow=True,
            Direction=pikepdf.Name.Up,
            Unknown=pikepdf.Name('/' + 'x' * 200),
        )
        pdf.save(input_file)
    check_ocrmypdf(
        input_file,
        outpdf,
        '--output-type',
        'pdfa',
        '--pdfa-backend',
        'ghostscript',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert pdf.Root.Lang == 'en'
        assert pdf.Root.ViewerPreferences == pikepdf.Dictionary(FitWindow=True)
    report = validate_written(outpdf, '2b')
    assert report.verdict == 'pass', report.summary()


@pytest.mark.parametrize(
    'output_args',
    [
        ('--output-type', 'pdf'),
        ('--output-type', 'pdfa-1'),
        ('--output-type', 'pdfa', '--pdfa-backend', 'ghostscript'),
    ],
)
def test_viewer_options(output_args, viewer_settings_pdf, outpdf):
    check_ocrmypdf(
        viewer_settings_pdf,
        outpdf,
        *output_args,
        '--viewer-fit-window',
        '--viewer-panel',
        'outlines',
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert pdf.Root.PageMode == pikepdf.Name.UseOutlines
        assert pdf.Root.ViewerPreferences == pikepdf.Dictionary(
            DisplayDocTitle=True,
            FitWindow=True,
            Direction=pikepdf.Name.R2L,
        )


@pytest.mark.parametrize(
    'panel, page_mode',
    [
        ('none', pikepdf.Name.UseNone),
        ('outlines', pikepdf.Name.UseOutlines),
        ('thumbnails', pikepdf.Name.UseThumbs),
    ],
)
def test_viewer_options_api(panel, page_mode, resources, outpdf):
    run_ocrmypdf_api(
        resources / 'graph.pdf',
        outpdf,
        '--viewer-show-title',
        '--viewer-panel',
        panel,
        '--plugin',
        'tests/plugins/tesseract_noop.py',
    )
    with pikepdf.open(outpdf) as pdf:
        assert pdf.Root.PageMode == page_mode
        assert pdf.Root.ViewerPreferences == pikepdf.Dictionary(DisplayDocTitle=True)
