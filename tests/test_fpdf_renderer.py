# SPDX-FileCopyrightText: 2025 James R. Barlow
# SPDX-FileCopyrightText: 2026 ItsLimitlezz
# SPDX-FileCopyrightText: 2026 linhongyu510
# SPDX-License-Identifier: MPL-2.0

"""Tests for fpdf2-based PDF renderer."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pikepdf
import pytest
from fpdf import FPDF

from ocrmypdf.font import MultiFontManager
from ocrmypdf.font.font_provider import BuiltinFontProvider
from ocrmypdf.fpdf_renderer import (
    DebugRenderOptions,
    Fpdf2MultiPageRenderer,
    Fpdf2PdfRenderer,
)
from ocrmypdf.hocrtransform.hocr_parser import HocrParser
from ocrmypdf.models.ocr_element import Baseline, BoundingBox, OcrClass, OcrElement

from .conftest import have_poppler_pdftotext


@pytest.fixture
def font_dir():
    """Return path to font directory."""
    return Path(__file__).parent.parent / "src" / "ocrmypdf" / "data"


@pytest.fixture
def multi_font_manager(font_dir):
    """Create MultiFontManager instance for testing."""
    return MultiFontManager(font_dir)


@pytest.fixture(params=['system', 'builtin'])
def any_font_manager(request, font_dir):
    """A font manager with system fonts, and one limited to the bundled fonts.

    The bundled fonts have no CJK glyphs, so the builtin variant exercises the
    glyphless Occulta fallback whatever fonts the host has installed.
    """
    if request.param == 'builtin':
        return MultiFontManager(font_provider=BuiltinFontProvider(font_dir))
    return MultiFontManager(font_dir)


@pytest.fixture
def resources():
    """Return path to test resources directory."""
    return Path(__file__).parent / "resources"


@pytest.fixture
def pdftotext():
    """Return a function to extract text from PDF using pdftotext.

    Skips the test if pdftotext is not available.
    """
    if not have_poppler_pdftotext():
        pytest.skip("poppler pdftotext not available")

    def extract_text(pdf_path: Path) -> str:
        return subprocess.check_output(
            ['pdftotext', '-enc', 'UTF-8', str(pdf_path), '-'],
            text=True,
            encoding='utf-8',
        )

    return extract_text


class TestFpdf2RendererImports:
    """Test that all fpdf2 renderer modules can be imported."""

    def test_imports(self):
        """Test that all fpdf_renderer modules can be imported."""
        from ocrmypdf.fpdf_renderer import (
            DebugRenderOptions,
            Fpdf2MultiPageRenderer,
            Fpdf2PdfRenderer,
        )

        assert DebugRenderOptions is not None
        assert Fpdf2PdfRenderer is not None
        assert Fpdf2MultiPageRenderer is not None


class TestDebugRenderOptions:
    """Test DebugRenderOptions dataclass."""

    def test_defaults(self):
        """Test default values."""
        opts = DebugRenderOptions()
        assert opts.render_baseline is False
        assert opts.render_line_bbox is False
        assert opts.render_word_bbox is False

    def test_custom_values(self):
        """Test custom values."""
        opts = DebugRenderOptions(
            render_baseline=True,
            render_line_bbox=True,
            render_word_bbox=True,
        )
        assert opts.render_baseline is True
        assert opts.render_line_bbox is True
        assert opts.render_word_bbox is True


class TestFpdf2PdfRenderer:
    """Test Fpdf2PdfRenderer."""

    def test_requires_page_element(self, multi_font_manager):
        """Test that renderer requires ocr_page element."""
        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        # Create a non-page element
        word = OcrElement(
            ocr_class=OcrClass.WORD,
            text="test",
            bbox=BoundingBox(left=0, top=0, right=100, bottom=20),
        )

        with pytest.raises(ValueError, match="Root element must be ocr_page"):
            Fpdf2PdfRenderer(
                page=word,
                dpi=300,
                multi_font_manager=multi_font_manager,
            )

    def test_requires_bbox(self, multi_font_manager):
        """Test that renderer requires page with bounding box."""
        from ocrmypdf.models.ocr_element import OcrElement

        page = OcrElement(ocr_class=OcrClass.PAGE)

        with pytest.raises(ValueError, match="Page must have bounding box"):
            Fpdf2PdfRenderer(
                page=page,
                dpi=300,
                multi_font_manager=multi_font_manager,
            )

    def test_render_simple_page(self, multi_font_manager, tmp_path):
        """Test rendering a simple page with one word."""
        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        # Create a simple page with one word
        word = OcrElement(
            ocr_class=OcrClass.WORD,
            text="Hello",
            bbox=BoundingBox(left=100, top=100, right=200, bottom=130),
        )
        line = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=100, top=100, right=200, bottom=130),
            children=[word],
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line],
        )

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,  # 1:1 mapping to PDF points
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "test_simple.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0

    def test_render_invisible_text(self, multi_font_manager, tmp_path):
        """Test rendering invisible text (OCR layer)."""
        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        word = OcrElement(
            ocr_class=OcrClass.WORD,
            text="Invisible",
            bbox=BoundingBox(left=100, top=100, right=250, bottom=130),
        )
        line = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=100, top=100, right=250, bottom=130),
            children=[word],
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line],
        )

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=True,  # This is the default
        )

        output_path = tmp_path / "test_invisible.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0


class TestFpdf2MultiPageRenderer:
    """Test Fpdf2MultiPageRenderer."""

    def test_requires_pages(self, multi_font_manager):
        """Test that renderer requires at least one page."""
        with pytest.raises(ValueError, match="No pages to render"):
            renderer = Fpdf2MultiPageRenderer(
                pages_data=[],
                multi_font_manager=multi_font_manager,
            )
            renderer.render(Path("/tmp/test.pdf"))

    def test_render_multiple_pages(self, multi_font_manager, tmp_path):
        """Test rendering multiple pages."""
        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        pages_data = []
        for i in range(3):
            word = OcrElement(
                ocr_class=OcrClass.WORD,
                text=f"Page{i + 1}",
                bbox=BoundingBox(left=100, top=100, right=200, bottom=130),
            )
            line = OcrElement(
                ocr_class=OcrClass.LINE,
                bbox=BoundingBox(left=100, top=100, right=200, bottom=130),
                children=[word],
            )
            page = OcrElement(
                ocr_class=OcrClass.PAGE,
                bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
                children=[line],
            )
            pages_data.append((i + 1, page, 72))

        renderer = Fpdf2MultiPageRenderer(
            pages_data=pages_data,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "test_multipage.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0


class TestFpdf2RendererWithHocr:
    """Test fpdf2 renderer with actual hOCR files."""

    def test_render_latin_hocr(self, resources, multi_font_manager, tmp_path):
        """Test rendering Latin text from hOCR."""
        hocr_path = resources / "latin.hocr"
        if not hocr_path.exists():
            pytest.skip("latin.hocr not found")

        parser = HocrParser(hocr_path)
        page = parser.parse()

        # Ensure we got a page
        assert page.ocr_class == OcrClass.PAGE
        assert page.bbox is not None

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=300,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "latin_fpdf2.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0

    def test_render_cjk_hocr(self, resources, multi_font_manager, tmp_path):
        """Test rendering CJK text from hOCR."""
        hocr_path = resources / "cjk.hocr"
        if not hocr_path.exists():
            pytest.skip("cjk.hocr not found")

        parser = HocrParser(hocr_path)
        page = parser.parse()

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=300,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "cjk_fpdf2.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0

    def test_render_arabic_hocr(self, resources, multi_font_manager, tmp_path):
        """Test rendering Arabic text from hOCR."""
        hocr_path = resources / "arabic.hocr"
        if not hocr_path.exists():
            pytest.skip("arabic.hocr not found")

        parser = HocrParser(hocr_path)
        page = parser.parse()

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=300,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "arabic_fpdf2.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0

    def test_render_hello_world_scripts_hocr(
        self, resources, multi_font_manager, tmp_path
    ):
        """Test rendering comprehensive multilingual 'Hello!' hOCR file.

        This tests all major scripts including:
        - Latin (English, Spanish, French, German, Italian, Polish, Portuguese, Turkish)
        - Cyrillic (Russian)
        - Greek
        - CJK (Chinese Simplified, Chinese Traditional, Japanese, Korean)
        - Devanagari (Hindi)
        - Arabic (RTL)
        - Hebrew (RTL)

        Also includes rotated baselines to exercise skew handling.
        """
        hocr_path = resources / "hello_world_scripts.hocr"
        if not hocr_path.exists():
            pytest.skip("hello_world_scripts.hocr not found")

        parser = HocrParser(hocr_path)
        page = parser.parse()

        # Verify we parsed the page correctly
        assert page.ocr_class == OcrClass.PAGE
        assert page.bbox is not None
        # Should have 2550x3300 at 300 DPI
        assert page.bbox.right == 2550
        assert page.bbox.bottom == 3300

        # Test with visible text for visual inspection
        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=300,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "hello_world_scripts_fpdf2.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0

    def test_render_hello_world_scripts_multipage(
        self, resources, multi_font_manager, tmp_path
    ):
        """Test rendering hello_world_scripts.hocr using MultiPageRenderer.

        Uses Fpdf2MultiPageRenderer to render the multilingual test file,
        demonstrating font handling across all major writing systems.
        """
        hocr_path = resources / "hello_world_scripts.hocr"
        if not hocr_path.exists():
            pytest.skip("hello_world_scripts.hocr not found")

        parser = HocrParser(hocr_path)
        page = parser.parse()

        # Build pages_data list as expected by MultiPageRenderer
        pages_data = [(1, page, 300)]  # (page_number, page_element, dpi)

        renderer = Fpdf2MultiPageRenderer(
            pages_data=pages_data,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "hello_world_scripts_multipage.pdf"
        renderer.render(output_path)

        assert output_path.exists()
        assert output_path.stat().st_size > 0

    @pytest.mark.parametrize(
        'content',
        [
            pytest.param(
                """<span class='ocr_line' title='bbox 100 100 300 150'>
                    <span class='ocrx_word' title='bbox 100 100 200 150'>Hello</span>
                    <span class='ocrx_word' title='bbox 210 100 300 150'>World</span>
                </span>""",
                id='lines-without-paragraph',
            ),
            pytest.param(
                """<span class='ocrx_word' title='bbox 100 100 200 150'>Hello</span>
                <span class='ocrx_word' title='bbox 210 100 300 150'>World</span>""",
                id='words-only',
            ),
        ],
    )
    def test_render_hocr_without_paragraphs(
        self, content, multi_font_manager, tmp_path
    ):
        """Text is rendered when the hOCR has no ocr_par elements.

        Not every OCR engine groups lines into paragraphs, and some output has
        words with no lines at all.
        """
        from pdfminer.high_level import extract_text

        hocr_path = tmp_path / "no_paragraphs.hocr"
        hocr_path.write_text(
            "<html><body><div class='ocr_page' title='bbox 0 0 1000 500'>"
            f"{content}</div></body></html>",
            encoding='utf-8',
        )
        page = HocrParser(hocr_path).parse()

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )
        output_path = tmp_path / "no_paragraphs.pdf"
        renderer.render(output_path)

        assert extract_text(str(output_path)).strip() == 'Hello World'

    def test_render_lines_around_paragraph(self, multi_font_manager, tmp_path):
        """A standalone header and footer must survive alongside a paragraph."""
        from pdfminer.high_level import extract_text

        hocr_path = tmp_path / "mixed.hocr"
        hocr_path.write_text(
            """<html xmlns="http://www.w3.org/1999/xhtml"><body>
            <div class="ocr_page" title="bbox 0 0 1000 500">
              <div class="ocr_carea">
                <span class="ocr_header" title="bbox 10 10 110 40">
                  <span class="ocrx_word" title="bbox 10 10 110 40">Header</span>
                </span>
                <p class="ocr_par" lang="en" title="bbox 10 100 110 130">
                  <span class="ocr_line" title="bbox 10 100 110 130">
                    <span class="ocrx_word" title="bbox 10 100 110 130">Body</span>
                  </span>
                </p>
              </div>
              <span class="ocr_footer" title="bbox 10 200 110 230">
                <span class="ocrx_word" title="bbox 10 200 110 230">Footer</span>
              </span>
            </div></body></html>""",
            encoding='utf-8',
        )
        page = HocrParser(hocr_path).parse()
        assert [child.ocr_class for child in page.children] == [
            'ocr_header',
            'ocr_par',
            'ocr_footer',
        ]
        assert [line.language for line in page.lines] == [None, 'en', None]
        assert [word.text for word in page.words] == ['Header', 'Body', 'Footer']

        output_path = tmp_path / "mixed.pdf"
        Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        ).render(output_path)
        assert extract_text(str(output_path)).split() == ['Header', 'Body', 'Footer']

    def test_render_hocr_words_around_line(self, multi_font_manager, tmp_path):
        """A valid line must not suppress words elsewhere on the page."""
        from pdfminer.high_level import extract_text

        hocr_path = tmp_path / "mixed_words.hocr"
        hocr_path.write_text(
            """<html xmlns="http://www.w3.org/1999/xhtml"><body>
            <div class="ocr_page" title="bbox 0 0 1000 500">
              <div class="ocr_carea">
                <span class="ocrx_word" title="bbox 10 10 110 40">Header</span>
                <span class="ocr_line" title="bbox 10 100 110 130">
                  <span class="ocrx_word" title="bbox 10 100 110 130">Body</span>
                </span>
              </div>
              <span class="ocrx_word" title="bbox 10 200 110 230">Footer</span>
            </div></body></html>""",
            encoding='utf-8',
        )
        page = HocrParser(hocr_path).parse()
        assert [word.text for word in page.words] == ['Header', 'Body', 'Footer']

        output_path = tmp_path / "mixed_words.pdf"
        Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        ).render(output_path)
        assert extract_text(str(output_path)).split() == ['Header', 'Body', 'Footer']

    @pytest.mark.parametrize(
        'elements, expected',
        [
            pytest.param(
                [
                    OcrElement(
                        ocr_class=OcrClass.WORD,
                        text='Header',
                        bbox=BoundingBox(left=10, top=10, right=110, bottom=40),
                    ),
                    OcrElement(
                        ocr_class=OcrClass.PARAGRAPH,
                        bbox=BoundingBox(left=10, top=100, right=110, bottom=130),
                        children=[
                            OcrElement(
                                ocr_class=OcrClass.LINE,
                                bbox=BoundingBox(
                                    left=10, top=100, right=110, bottom=130
                                ),
                                children=[
                                    OcrElement(
                                        ocr_class=OcrClass.WORD,
                                        text='Body',
                                        bbox=BoundingBox(
                                            left=10, top=100, right=110, bottom=130
                                        ),
                                    )
                                ],
                            )
                        ],
                    ),
                    OcrElement(
                        ocr_class=OcrClass.WORD,
                        text='Footer',
                        bbox=BoundingBox(left=10, top=200, right=110, bottom=230),
                    ),
                ],
                [['Header'], ['Body'], ['Footer']],
                id='above-and-below-paragraph',
            ),
            pytest.param(
                [
                    OcrElement(
                        ocr_class=OcrClass.WORD,
                        text='12',
                        bbox=BoundingBox(left=10, top=100, right=40, bottom=130),
                    ),
                    OcrElement(
                        ocr_class=OcrClass.LINE,
                        bbox=BoundingBox(left=100, top=100, right=200, bottom=130),
                        children=[
                            OcrElement(
                                ocr_class=OcrClass.WORD,
                                text='Body',
                                bbox=BoundingBox(
                                    left=100, top=100, right=200, bottom=130
                                ),
                            )
                        ],
                    ),
                    OcrElement(
                        ocr_class=OcrClass.WORD,
                        text='see',
                        bbox=BoundingBox(left=300, top=100, right=350, bottom=130),
                    ),
                    OcrElement(
                        ocr_class=OcrClass.WORD,
                        text='note',
                        bbox=BoundingBox(left=360, top=100, right=420, bottom=130),
                    ),
                ],
                [['12'], ['Body'], ['see', 'note']],
                id='both-sides-of-line',
            ),
        ],
    )
    def test_loose_words_are_rendered_in_page_order(
        self, multi_font_manager, monkeypatch, elements, expected
    ):
        """Words outside lines stay where the page has them among its lines."""
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=1000, bottom=500),
            children=elements,
        )
        renderer = Fpdf2PdfRenderer(
            page=page, dpi=72, multi_font_manager=multi_font_manager
        )
        rendered = []
        monkeypatch.setattr(
            renderer,
            '_render_line',
            lambda pdf, line: rendered.append([word.text for word in line.words]),
        )
        renderer.render_to_pdf(FPDF(unit='pt'))
        assert rendered == expected

    def test_render_hocr_words_only_on_two_rows(self, multi_font_manager, tmp_path):
        """Words with no lines are grouped into one line per row.

        Each row is drawn as one text object, so its words share one font size
        and baseline instead of each word being sized on its own.
        """
        import pikepdf
        from pdfminer.high_level import extract_text

        hocr_path = tmp_path / "words_only.hocr"
        hocr_path.write_text(
            "<html><body><div class='ocr_page' title='bbox 0 0 1000 500'>"
            "<span class='ocrx_word' title='bbox 100 100 200 150'>Hello</span>"
            "<span class='ocrx_word' title='bbox 210 104 300 152'>World</span>"
            "<span class='ocrx_word' title='bbox 100 300 200 350'>Second</span>"
            "<span class='ocrx_word' title='bbox 210 300 300 350'>row</span>"
            "</div></body></html>",
            encoding='utf-8',
        )
        page = HocrParser(hocr_path).parse()

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )
        output_path = tmp_path / "words_only.pdf"
        renderer.render(output_path)

        lines = extract_text(str(output_path)).split('\n')
        assert [ln.strip() for ln in lines if ln.strip()] == [
            'Hello World',
            'Second row',
        ]

        with pikepdf.open(output_path) as pdf:
            ops = pikepdf.parse_content_stream(pdf.pages[0])
            text_objects = [op for _, op in ops if str(op) == 'BT']
        assert len(text_objects) == 2


class TestWordSegmentation:
    """Test that rendered PDFs have proper word segmentation for pdfminer.six."""

    def test_word_segmentation_with_pdfminer(self, multi_font_manager, tmp_path):
        """Test that pdfminer.six can extract words with proper spacing.

        This test verifies that explicit space characters are inserted between
        words so that pdfminer.six (and similar PDF readers) can properly
        segment words during text extraction.
        """
        from pdfminer.high_level import extract_text

        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        # Create a page with multiple words on one line
        word1 = OcrElement(
            ocr_class=OcrClass.WORD,
            text="Hello",
            bbox=BoundingBox(left=100, top=100, right=200, bottom=130),
        )
        word2 = OcrElement(
            ocr_class=OcrClass.WORD,
            text="World",
            bbox=BoundingBox(left=220, top=100, right=320, bottom=130),
        )
        word3 = OcrElement(
            ocr_class=OcrClass.WORD,
            text="Test",
            bbox=BoundingBox(left=340, top=100, right=420, bottom=130),
        )
        line = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=100, top=100, right=420, bottom=130),
            children=[word1, word2, word3],
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line],
        )

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,  # 1:1 mapping to PDF points
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "test_word_segmentation.pdf"
        renderer.render(output_path)

        # Extract text using pdfminer.six
        extracted_text = extract_text(str(output_path))

        # Verify words are separated by spaces
        assert "Hello" in extracted_text
        assert "World" in extracted_text
        assert "Test" in extracted_text

        # The text should NOT be run together like "HelloWorldTest"
        assert "HelloWorld" not in extracted_text
        assert "WorldTest" not in extracted_text

        # Verify proper word segmentation - words should be separated
        # (allowing for whitespace variations)
        words_found = extracted_text.split()
        assert "Hello" in words_found
        assert "World" in words_found
        assert "Test" in words_found

    @pytest.mark.parametrize(
        ('tokens', 'spaces', 'expected'),
        [
            (['한국어', '지도', '지도'], [True, False, None], '한국어 지도지도'),
            (['汉语', '地图', '地图'], [True, False, None], '汉语 地图地图'),
            (['漢語', '地圖', '地圖'], [True, False, None], '漢語 地圖地圖'),
            (['Map', '456', '!'], [None, False, None], 'Map 456!'),
            (['東京', '地図', '帳'], [None, None, None], '東京地図帳'),
        ],
    )
    def test_word_space_after(
        self, any_font_manager, tmp_path, tokens, spaces, expected
    ):
        """Explicit word breaks survive even when the ink boxes touch (#1798)."""
        import pypdfium2 as pdfium

        words = [
            OcrElement(
                ocr_class=OcrClass.WORD,
                text=text,
                bbox=BoundingBox(50 + i * 40, 50, 90 + i * 40, 70),
                space_after=space,
            )
            for i, (text, space) in enumerate(zip(tokens, spaces, strict=True))
        ]
        line = OcrElement(
            OcrClass.LINE, bbox=BoundingBox(50, 50, 170, 70), children=words
        )
        page = OcrElement(
            OcrClass.PAGE, bbox=BoundingBox(0, 0, 300, 200), children=[line]
        )
        path = tmp_path / 'word_breaks.pdf'
        Fpdf2PdfRenderer(page=page, dpi=72, multi_font_manager=any_font_manager).render(
            path
        )

        # PDFium also handles the custom CMaps used for subsetted Noto CJK.
        with pdfium.PdfDocument(path) as doc:
            text_page = doc[0].get_textpage()
            assert text_page.get_text_bounded().strip() == expected

    def test_explicit_space_keeps_word_width(self, any_font_manager, tmp_path):
        """A space between CJK words must not stretch the first word into the gap."""

        def scales(gap):
            words = [
                OcrElement(
                    OcrClass.WORD,
                    bbox=BoundingBox(x, 50, x + 40, 70),
                    text="地图",
                    space_after=True,
                )
                for x in (50, 90 + gap)
            ]
            line = OcrElement(
                OcrClass.LINE, bbox=BoundingBox(50, 50, 130 + gap, 70), children=words
            )
            page = OcrElement(
                OcrClass.PAGE, bbox=BoundingBox(0, 0, 300, 200), children=[line]
            )
            path = tmp_path / f'gap-{gap}.pdf'
            Fpdf2PdfRenderer(
                page=page, dpi=72, multi_font_manager=any_font_manager
            ).render(path)
            with pikepdf.open(path) as pdf:
                return [
                    float(op.operands[0])
                    for op in pikepdf.parse_content_stream(pdf.pages[0])
                    if str(op.operator) == 'Tz'
                ]

        near, far = scales(16), scales(30)
        assert near
        assert near == far
        # Touching words leave no room for the space, so the first makes some
        first, last = scales(0)
        assert first < near[0]
        assert last == near[1]

    #: Ways a line can read: the angle of the line, and whether the next word
    #: has the greater coordinate along it
    LAYOUTS = {
        'latin': (['Map', '456', 'Grid'], None, 1),
        'rtl': (['שלום', 'עולם', 'טוב'], None, -1),
        'down': (['Map', '456', 'Grid'], 270.0, 1),
        'up': (['Map', '456', 'Grid'], 90.0, -1),
    }

    def _extract_line(
        self, font_manager, path, pdftotext, tokens, spaces, gap, angle=None, step=1
    ):
        """Render words 40 long and ``gap`` apart, and extract them two ways."""
        import pypdfium2 as pdfium

        words = []
        for i, (text, space) in enumerate(zip(tokens, spaces, strict=True)):
            at = 50 + (i if step > 0 else len(tokens) - 1 - i) * (40 + gap)
            box = (at, 50, at + 40, 70) if angle is None else (50, at, 70, at + 40)
            words.append(
                OcrElement(
                    OcrClass.WORD, bbox=BoundingBox(*box), text=text, space_after=space
                )
            )
        end = 50 + len(tokens) * (40 + gap) - gap
        box = (50, 50, end, 70) if angle is None else (50, 50, 70, end)
        line = OcrElement(
            OcrClass.LINE, bbox=BoundingBox(*box), children=words, textangle=angle
        )
        page = OcrElement(
            OcrClass.PAGE, bbox=BoundingBox(0, 0, 400, 400), children=[line]
        )
        Fpdf2PdfRenderer(page=page, dpi=72, multi_font_manager=font_manager).render(
            path
        )
        with pdfium.PdfDocument(path) as doc:
            by_pdfium = doc[0].get_textpage().get_text_bounded()
        return [
            re.sub('[\u200e\u200f\u202a-\u202e]', '', text).strip()
            for text in (by_pdfium, pdftotext(path))
        ]

    @pytest.mark.parametrize('layout', LAYOUTS)
    @pytest.mark.parametrize('gap', [0, 8])
    def test_space_after_in_each_direction(
        self, any_font_manager, tmp_path, pdftotext, layout, gap
    ):
        """The flag describes the next word in reading order, wherever it is."""
        tokens, angle, step = self.LAYOUTS[layout]
        texts = self._extract_line(
            any_font_manager,
            tmp_path / 'line.pdf',
            pdftotext,
            tokens,
            [False, True, None],
            gap,
            angle,
            step,
        )
        assert texts == [f'{tokens[0]}{tokens[1]} {tokens[2]}'] * 2

    def test_no_space_leaves_wide_gap(self, any_font_manager, tmp_path, pdftotext):
        """A word is not stretched across a column gap to meet the next."""
        texts = self._extract_line(
            any_font_manager,
            tmp_path / 'line.pdf',
            pdftotext,
            ['Map', 'Grid'],
            [False, None],
            120,
        )
        assert [text.split() for text in texts] == [['Map', 'Grid']] * 2

    def test_space_after_last_word_is_ignored(
        self, any_font_manager, tmp_path, pdftotext
    ):
        """Line ends are the same whatever the last word says."""
        contents = []
        for space in (None, True, False):
            path = tmp_path / f'{space}.pdf'
            for tokens in (['Map', 'Grid'], ['東京', '地図']):
                self._extract_line(
                    any_font_manager, path, pdftotext, tokens, [None, space], 8
                )
                with pikepdf.open(path) as pdf:
                    contents.append(pdf.pages[0].Contents.read_bytes())
        assert contents[:2] == contents[2:4] == contents[4:]

    def test_cjk_no_spurious_spaces(self, multi_font_manager, tmp_path, pdftotext):
        """Test that CJK text does not get spurious spaces inserted.

        CJK scripts don't use spaces between characters/words, so we should
        not insert spaces between adjacent CJK words.

        Uses pdftotext (poppler) instead of pdfminer.six because the latter
        cannot decode the custom Encoding CMap that fpdf2 >= 2.8.7 emits for
        subsetted CFF-based CID fonts (e.g. NotoSansCJK).
        """
        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        # Create a page with CJK words (Chinese characters)
        # 你好 = "Hello" in Chinese
        # 世界 = "World" in Chinese
        word1 = OcrElement(
            ocr_class=OcrClass.WORD,
            text="你好",
            bbox=BoundingBox(left=100, top=100, right=160, bottom=130),
        )
        word2 = OcrElement(
            ocr_class=OcrClass.WORD,
            text="世界",
            bbox=BoundingBox(left=170, top=100, right=230, bottom=130),
        )
        line = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=100, top=100, right=230, bottom=130),
            children=[word1, word2],
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line],
        )

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "test_cjk_segmentation.pdf"
        renderer.render(output_path)

        extracted_text = pdftotext(output_path)

        # CJK text should be present
        assert "你好" in extracted_text
        assert "世界" in extracted_text

        # There should NOT be spaces between CJK characters
        # (a space between the two words is acceptable, since they are
        # separated horizontally on the rendered page)
        extracted_chars = extracted_text.replace(" ", "").replace("\n", "")
        assert "你好世界" in extracted_chars or (
            "你好" in extracted_chars and "世界" in extracted_chars
        )

    def test_last_word_of_line_gets_trailing_space(self, multi_font_manager, tmp_path):
        """Regression test for #1731.

        The last word of a line must also emit a trailing space, otherwise an
        extractor whose newline heuristic does not fire for a small baseline
        shift (e.g. adjacent columns in a multi-column scan) glues it to the
        first word of the next line. Here two single-word lines share the same
        baseline and are horizontally adjacent, so nothing but an explicit
        trailing space on the first line's last word can separate them.
        """
        from pdfminer.high_level import extract_text

        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        word_a = OcrElement(
            ocr_class=OcrClass.WORD,
            text="Bijdrage",
            bbox=BoundingBox(left=100, top=100, right=180, bottom=112),
        )
        line_a = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=100, top=100, right=180, bottom=112),
            children=[word_a],
        )
        word_b = OcrElement(
            ocr_class=OcrClass.WORD,
            text="4835",
            bbox=BoundingBox(left=180, top=100, right=230, bottom=112),
        )
        line_b = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=180, top=100, right=230, bottom=112),
            children=[word_b],
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line_a, line_b],
        )

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=72,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "test_last_word_trailing_space.pdf"
        renderer.render(output_path)

        extracted_text = extract_text(str(output_path))

        # Without the trailing space the two words are extracted glued together.
        assert "Bijdrage4835" not in extracted_text
        words_found = extracted_text.split()
        assert "Bijdrage" in words_found
        assert "4835" in words_found

    @pytest.mark.parametrize('slope', [0.0, 0.05])
    def test_rtl_line_words_written_left_to_right(
        self, any_font_manager, tmp_path, slope
    ):
        """Words of a right-to-left line are written from left to right.

        pdf.js (Firefox) and MuPDF join glyphs into one line only while they
        move to the right, and apply the bidi algorithm to that line. Where the
        text steps back to the left they break the line, drop the space and
        put the pieces together in visual order, so a Hebrew line came out as
        one glued word (pdf.js) or one word per line (MuPDF).
        """
        import pikepdf

        from ocrmypdf.models.ocr_element import BoundingBox, OcrElement

        # Reading order: right to left on the page
        texts = ['שלום', 'עולם', 'זו', 'שורה', 'בעברית']
        words = []
        right = 500
        for text in texts:
            width = 14 * len(text)
            words.append(
                OcrElement(
                    ocr_class=OcrClass.WORD,
                    text=text,
                    bbox=BoundingBox(
                        left=right - width, top=100, right=right, bottom=116
                    ),
                )
            )
            right -= width + 10
        line = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(left=right + 10, top=100, right=500, bottom=116),
            baseline=Baseline(slope=slope, intercept=0),
            direction='rtl',
            children=words,
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line],
        )
        output_path = tmp_path / 'rtl_line.pdf'
        Fpdf2PdfRenderer(page=page, dpi=72, multi_font_manager=any_font_manager).render(
            output_path
        )

        with pikepdf.open(output_path) as pdf:
            starts = []
            x = 0.0
            for operands, operator in pikepdf.parse_content_stream(pdf.pages[0]):
                if str(operator) == 'BT':
                    x = 0.0
                elif str(operator) == 'Td':
                    x += float(operands[0])
                    starts.append(x)
        assert len(starts) == len(texts)
        assert starts == sorted(starts)

    def test_rtl_line_gaps_fitted(self):
        """The gaps between the words of a right-to-left line are fitted.

        pdf.js keeps a line in one text item only while each gap is between
        0.102 and 0.6 times the font size. At a wider or narrower gap it starts
        a new item, and it joins the items in the order they are written, which
        reverses the words of a right-to-left line.
        """
        from ocrmypdf.fpdf_renderer.renderer import (
            TextRun,
            WordRenderData,
            _PlacedWord,
        )

        font_size = 10.0
        space_width = 2.5

        def placed_word(left, width, space_on_left=True):
            word = WordRenderData(
                text='שלום',
                x_baseline=left,
                runs=(TextRun('f', 'םולש'),),
                word_tz=100.0,
                is_rtl=True,
                width=width,
                space_width=space_width,
            )
            start = left - space_width if space_on_left else left
            return _PlacedWord(start, 100.0, list(word.runs), word, space_on_left)

        # Word boxes from left to right; the gaps between them are -2 (the
        # boxes overlap), 3, 8 and 30
        boxes = [(0, 40), (38, 70), (73, 100), (108, 140), (170, 200)]
        placed = [placed_word(left, right - left) for left, right in boxes]
        Fpdf2PdfRenderer._fit_gaps_between_words(placed, font_size)

        ends = [p.word.x_baseline + p.word.width * p.word_tz / 100 for p in placed]
        gaps = [
            q.word.x_baseline - end
            for end, q in zip(ends[:-1], placed[1:], strict=True)
        ]
        # Overlapping words end 0.15 times the font size before the next one
        assert gaps[0] == pytest.approx(1.5)
        assert gaps[1] == pytest.approx(3)
        # A wide gap is narrowed to 0.5 times the font size
        assert gaps[2] == pytest.approx(5)
        # A gap of more than 1.5 times the font size separates columns
        assert gaps[3] == pytest.approx(30)
        # The space drawn on the left of a word is scaled with the word
        assert placed[0].start == pytest.approx(-space_width * placed[0].word_tz / 100)

        # A word without width is left alone, and a shrunk word with its space
        # on the right still starts at its box
        placed = [
            placed_word(0, 0),
            placed_word(10, 40, space_on_left=False),
            placed_word(48, 10),
        ]
        Fpdf2PdfRenderer._fit_gaps_between_words(placed, font_size)
        assert placed[0].word_tz == 100.0
        assert placed[1].word_tz == pytest.approx(100 * (48 - 1.5 - 10) / 40)
        assert placed[1].start == 10

    def test_latin_hocr_word_segmentation(
        self, resources, multi_font_manager, tmp_path
    ):
        """Test word segmentation with real Latin hOCR file."""
        from pdfminer.high_level import extract_text

        hocr_path = resources / "latin.hocr"
        if not hocr_path.exists():
            pytest.skip("latin.hocr not found")

        parser = HocrParser(hocr_path)
        page = parser.parse()

        renderer = Fpdf2PdfRenderer(
            page=page,
            dpi=300,
            multi_font_manager=multi_font_manager,
            invisible_text=False,
        )

        output_path = tmp_path / "latin_segmentation.pdf"
        renderer.render(output_path)

        # Extract text using pdfminer.six
        extracted_text = extract_text(str(output_path))

        # The Latin text should have proper word segmentation
        # Words should be separable
        words = extracted_text.split()
        assert len(words) > 0

        # Check that common English words are properly segmented
        # (not stuck together)
        text_no_newlines = extracted_text.replace("\n", " ")
        # There should be spaces in the extracted text
        assert " " in text_no_newlines


def _rotated_line_page(
    words: list[tuple[str, tuple[int, int, int, int]]],
    slope: float | None,
    confidence: float | None = None,
) -> OcrElement:
    """Build a page with one line whose rotation is encoded as a steep slope.

    Tesseract reports vertical and 90-degree rotated lines this way, without
    a textangle, and the sign of the slope is unreliable. If a line is exactly
    vertical, it leaves the baseline out as well (slope None).
    """
    baseline = None
    if slope is not None:
        # A steep line has a meaningless intercept, like the ones Tesseract gives
        baseline = Baseline(slope=slope, intercept=10032 if abs(slope) > 1 else 0)
    word_elements = [
        OcrElement(
            ocr_class=OcrClass.WORD,
            text=text,
            bbox=BoundingBox(left=box[0], top=box[1], right=box[2], bottom=box[3]),
            confidence=confidence,
        )
        for text, box in words
    ]
    line = OcrElement(
        ocr_class=OcrClass.LINE,
        bbox=BoundingBox(
            left=min(box[0] for _, box in words),
            top=min(box[1] for _, box in words),
            right=max(box[2] for _, box in words),
            bottom=max(box[3] for _, box in words),
        ),
        baseline=baseline,
        children=word_elements,
    )
    return OcrElement(
        ocr_class=OcrClass.PAGE,
        bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
        children=[line],
    )


# Vertical Japanese column, words stacked top to bottom with small gaps
VERTICAL_CJK_WORDS = [
    ("その", (300, 100, 330, 160)),
    ("まま", (300, 165, 330, 225)),
    ("男", (300, 230, 330, 260)),
]


class TestRotatedLines:
    """Lines whose rotation Tesseract encodes as a steep baseline slope (#1244)."""

    def _render(self, page, multi_font_manager, tmp_path) -> Path:
        output_path = tmp_path / "rotated.pdf"
        Fpdf2PdfRenderer(
            page=page, dpi=72, multi_font_manager=multi_font_manager
        ).render(output_path)
        return output_path

    @pytest.mark.parametrize('slope', [-912.0, 912.0, None])
    def test_vertical_cjk_no_spaces_and_in_order(
        self, slope, multi_font_manager, tmp_path, pdftotext
    ):
        page = _rotated_line_page(VERTICAL_CJK_WORDS, slope)
        output_path = self._render(page, multi_font_manager, tmp_path)
        text = pdftotext(output_path)
        assert "そのまま男" in text

    def test_gently_sloped_line_keeps_reading_order(
        self, multi_font_manager, tmp_path, pdftotext
    ):
        """Regression test for #1812.

        poppler keeps a line's words together only while each word's
        baseline stays within 0.5 x the font size of the line's first
        word (TextOutputDev.cc, maxIntraLineDelta). Before 17.14 the
        box-derived font size of a sloped line was inflated enough that
        this window covered the baseline drift of a ~1 degree slope; the
        cap by the engine's line metrics (#1778) shrank the window, and
        pdftotext now splits such a line in half and prints its right
        half before its left. The renderer must flatten the written
        baseline enough to keep the words inside the window.
        """
        from math import radians, tan

        # A 1 degree rise over ~470pt of line: ~8pt of drift against a
        # ~4pt window, so without flattening the line's tail escapes.
        slope = -tan(radians(1.0))
        word_texts = ["The", "Lessee", "hereby", "covenants", "with", "the", "Lessor"]
        word_elements = []
        x = 72.0
        for text in word_texts:
            width = 10.0 * len(text)
            bottom = 400.0 + slope * (x - 72.0)
            word_elements.append(
                OcrElement(
                    ocr_class=OcrClass.WORD,
                    text=text,
                    bbox=BoundingBox(
                        left=x, top=bottom - 12, right=x + width, bottom=bottom
                    ),
                )
            )
            x += width + 6.0
        line = OcrElement(
            ocr_class=OcrClass.LINE,
            bbox=BoundingBox(
                left=72,
                top=400.0 + slope * (x - 72.0) - 12,
                right=x - 6.0,
                bottom=400.0,
            ),
            baseline=Baseline(slope=slope, intercept=0),
            # Engine metrics of a real Tesseract line, so the font-size
            # cap of #1778 fires: a true size of ~8pt against the ~20pt
            # hull the slope inflates the line box to.
            x_size=9.0,
            x_descenders=1.5,
            children=word_elements,
        )
        page = OcrElement(
            ocr_class=OcrClass.PAGE,
            bbox=BoundingBox(left=0, top=0, right=612, bottom=792),
            children=[line],
        )
        output_path = self._render(page, multi_font_manager, tmp_path)
        extracted = " ".join(pdftotext(output_path).split())
        assert " ".join(word_texts) in extracted

    @pytest.mark.parametrize('slope', [-912.0, 912.0, None])
    def test_vertical_cjk_no_spaces_pdfium(self, slope, any_font_manager, tmp_path):
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page(VERTICAL_CJK_WORDS, slope)
        output_path = self._render(page, any_font_manager, tmp_path)
        pdf = pdfium.PdfDocument(output_path)
        text = pdf[0].get_textpage().get_text_range()
        assert text.strip() == "そのまま男"

    @pytest.mark.parametrize('slope', [-211.8, 211.8, None])
    def test_long_vertical_line_slight_slope(self, slope, multi_font_manager, tmp_path):
        """A near-vertical slope must not tilt a long column of text.

        Tesseract's slope for a vertical line deviates from vertical by a
        fraction of a degree; rendered faithfully, the baseline drifts across
        the column and poppler's raw mode splits words along the way.
        """
        text = "次の瞬間背中いや休全体に衝撃が走る"
        words = [
            (char, (300, 100 + 36 * i, 336, 130 + 36 * i))
            for i, char in enumerate(text)
        ]
        page = _rotated_line_page(words, slope)
        output_path = self._render(page, multi_font_manager, tmp_path)
        raw = subprocess.check_output(
            ['pdftotext', '-raw', '-enc', 'UTF-8', str(output_path), '-'],
            text=True,
            encoding='utf-8',
        )
        assert raw.strip() == text

    @pytest.mark.parametrize('slope', [-912.0, 912.0, None])
    def test_vertical_single_word_reads_top_to_bottom(
        self, slope, any_font_manager, tmp_path
    ):
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page([("男の両足", (300, 100, 330, 220))], slope)
        output_path = self._render(page, any_font_manager, tmp_path)
        pdf = pdfium.PdfDocument(output_path)
        textpage = pdf[0].get_textpage()
        assert textpage.get_text_range().strip() == "男の両足"
        page_height = pdf[0].get_height()
        # First character is at the top of the column (pdfium y is up)
        _, _, _, first_top = textpage.get_charbox(0)
        _, _, _, last_top = textpage.get_charbox(3)
        assert page_height - first_top < page_height - last_top

    @pytest.mark.parametrize('slope', [-912.0, 912.0, None])
    def test_vertical_word_fills_its_box(self, slope, any_font_manager, tmp_path):
        """A vertical word's glyphs should span its box along the column.

        The word's advance must be scaled to the box length measured along
        the baseline, not to the column's thickness.
        """
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page(VERTICAL_CJK_WORDS, slope)
        output_path = self._render(page, any_font_manager, tmp_path)
        pdf = pdfium.PdfDocument(output_path)
        textpage = pdf[0].get_textpage()
        page_height = pdf[0].get_height()
        # The first word "その" occupies y=100..160 in page (y-down) coords
        boxes = [textpage.get_charbox(i) for i in range(2)]
        top = min(page_height - b[3] for b in boxes)
        bottom = max(page_height - b[1] for b in boxes)
        assert bottom - top > 0.85 * 60

    @pytest.mark.parametrize('slope', [-300.0, 300.0, None])
    @pytest.mark.parametrize('upward', [True, False], ids=['upward', 'downward'])
    def test_rotated_latin(self, upward, slope, multi_font_manager, tmp_path):
        """Latin text rotated 90 degrees, reading up or down the page (#1632).

        Each word's first letter must be at the reading start of that word's
        box, whichever sign Tesseract gave the slope.
        """
        pdfium = pytest.importorskip('pypdfium2')
        top_box, bottom_box = (300, 280, 330, 380), (300, 400, 330, 500)
        if upward:
            words = [("Hello", bottom_box), ("World", top_box)]
        else:
            words = [("Hello", top_box), ("World", bottom_box)]
        page = _rotated_line_page(words, slope)
        output_path = self._render(page, multi_font_manager, tmp_path)
        pdf = pdfium.PdfDocument(output_path)
        textpage = pdf[0].get_textpage()
        text = textpage.get_text_range()
        assert text.split() == ["Hello", "World"]
        page_height = pdf[0].get_height()

        def centre_y(char_index):
            _, bottom, _, top = textpage.get_charbox(char_index)
            return page_height - (top + bottom) / 2

        for word, box in words:
            first = text.index(word)
            first_y = centre_y(first)
            last_y = centre_y(first + len(word) - 1)
            assert box[1] <= first_y <= box[3]
            assert box[1] <= last_y <= box[3]
            if upward:
                assert first_y > last_y
            else:
                assert first_y < last_y

        # Glyphs lie across the column, not beside it
        for i, char in enumerate(text):
            if char.strip():
                left, _, right, _ = textpage.get_charbox(i)
                assert 295 <= (left + right) / 2 <= 335, char

    @pytest.mark.parametrize('slope', [-912.0, 912.0, None])
    def test_vertical_cjk_glyphs_within_column(self, slope, any_font_manager, tmp_path):
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page(VERTICAL_CJK_WORDS, slope)
        output_path = self._render(page, any_font_manager, tmp_path)
        textpage = pdfium.PdfDocument(output_path)[0].get_textpage()
        for i in range(textpage.count_chars()):
            left, _, right, _ = textpage.get_charbox(i)
            assert left >= 300 and right <= 330

    def test_exactly_vertical_single_latin_word(self, multi_font_manager, tmp_path):
        """Nothing shows the direction of one word: Tesseract reads downward."""
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page([("Temperature", (300, 100, 330, 260))], None)
        output_path = self._render(page, multi_font_manager, tmp_path)
        pdf = pdfium.PdfDocument(output_path)
        textpage = pdf[0].get_textpage()
        assert textpage.get_text_range().strip() == "Temperature"
        page_height = pdf[0].get_height()
        _, _, _, first_top = textpage.get_charbox(0)
        _, last_bottom, _, _ = textpage.get_charbox(len("Temperature") - 1)
        assert page_height - first_top == pytest.approx(100, abs=3)
        assert page_height - last_bottom == pytest.approx(260, abs=3)

    @pytest.mark.parametrize(
        ('confidence', 'expected'),
        [(0.95, "The quick brown fox"), (0.25, "")],
        ids=['legible', 'misread'],
    )
    def test_exactly_vertical_line_confidence(
        self, confidence, expected, multi_font_manager, tmp_path, pdftotext
    ):
        """Tesseract misreads text that runs up the page: such lines are dropped."""
        words = [
            ("The", (300, 100, 330, 145)),
            ("quick", (300, 155, 330, 230)),
            ("brown", (300, 240, 330, 325)),
            ("fox", (300, 335, 330, 380)),
        ]
        page = _rotated_line_page(words, None, confidence)
        output_path = self._render(page, multi_font_manager, tmp_path)
        assert " ".join(pdftotext(output_path).split()) == expected

    def test_short_word_without_baseline_stays_horizontal(
        self, multi_font_manager, tmp_path
    ):
        """OCR engines may leave the baseline out of horizontal lines too."""
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page([("1.", (100, 100, 122, 130))], None)
        output_path = self._render(page, multi_font_manager, tmp_path)
        textpage = pdfium.PdfDocument(output_path)[0].get_textpage()
        assert textpage.get_text_range().strip() == "1."
        assert textpage.get_charbox(0)[2] <= textpage.get_charbox(1)[0]

    @pytest.mark.parametrize('slope', [0.0, None])
    def test_horizontal_latin_unchanged(self, slope, multi_font_manager, tmp_path):
        pdfium = pytest.importorskip('pypdfium2')
        words = [
            ("Alpha", (100, 100, 180, 130)),
            ("Beta", (195, 100, 260, 130)),
            ("Gamma", (275, 100, 380, 130)),
        ]
        page = _rotated_line_page(words, slope)
        output_path = self._render(page, multi_font_manager, tmp_path)
        textpage = pdfium.PdfDocument(output_path)[0].get_textpage()
        assert textpage.get_text_range().split() == ["Alpha", "Beta", "Gamma"]
        # "Alpha" spans its box horizontally
        left = textpage.get_charbox(0)[0]
        right = textpage.get_charbox(4)[2]
        assert left == pytest.approx(100, abs=3)
        assert right == pytest.approx(180, abs=3)

    def test_horizontal_cjk_small_gap_no_inferred_space(
        self, any_font_manager, tmp_path
    ):
        """Adjacent CJK words with a small gap should not gain a space."""
        pdfium = pytest.importorskip('pypdfium2')
        words = [
            ("你好", (100, 100, 160, 130)),
            ("世界", (170, 100, 230, 130)),
        ]
        page = _rotated_line_page(words, 0.0)
        output_path = self._render(page, any_font_manager, tmp_path)
        text = pdfium.PdfDocument(output_path)[0].get_textpage().get_text_range()
        assert text.strip() == "你好世界"

    @pytest.mark.parametrize('gap', [0, 10])
    def test_korean_words_are_separated(self, gap, any_font_manager, tmp_path):
        """Korean is written with spaces, unlike Chinese and Japanese (#1798)."""
        pdfium = pytest.importorskip('pypdfium2')
        words = [
            ("한국어", (100, 100, 190, 130)),
            ("지도", (190 + gap, 100, 250 + gap, 130)),
            ("지도", (250 + 2 * gap, 100, 310 + 2 * gap, 130)),
        ]
        page = _rotated_line_page(words, 0.0)
        output_path = self._render(page, any_font_manager, tmp_path)
        text = pdfium.PdfDocument(output_path)[0].get_textpage().get_text_range()
        assert text.strip() == "한국어 지도 지도"

    def test_vertical_korean_word_reads_downward(self, any_font_manager, tmp_path):
        pdfium = pytest.importorskip('pypdfium2')
        page = _rotated_line_page([("한국어", (300, 100, 330, 190))], 912.0)
        output_path = self._render(page, any_font_manager, tmp_path)
        textpage = pdfium.PdfDocument(output_path)[0].get_textpage()
        assert textpage.get_text_range().strip() == "한국어"
        # PDF y increases upward
        assert textpage.get_charbox(0)[3] > textpage.get_charbox(2)[3]

    def test_horizontal_cjk_wide_gap_keeps_separation(self, any_font_manager, tmp_path):
        """CJK words far apart are not stretched to meet each other."""
        pdfium = pytest.importorskip('pypdfium2')
        words = [
            ("你好", (100, 100, 160, 130)),
            ("世界", (400, 100, 460, 130)),
        ]
        page = _rotated_line_page(words, 0.0)
        output_path = self._render(page, any_font_manager, tmp_path)
        textpage = pdfium.PdfDocument(output_path)[0].get_textpage()
        # "好" ends near the right edge of its own box
        assert textpage.get_charbox(1)[2] < 170

    def test_horizontal_cjk_pdfium(self, any_font_manager, tmp_path):
        """Every character of a horizontal CJK line is extracted by pdfium."""
        pdfium = pytest.importorskip('pypdfium2')
        words = [
            ("その", (100, 300, 160, 330)),
            ("まま", (165, 300, 225, 330)),
            ("男", (230, 300, 260, 330)),
        ]
        page = _rotated_line_page(words, 0.0)
        output_path = self._render(page, any_font_manager, tmp_path)
        text = pdfium.PdfDocument(output_path)[0].get_textpage().get_text_range()
        assert text.strip() == "そのまま男"

    @pytest.mark.parametrize('slope', [0.0, 912.0, None])
    def test_cjk_combining_mark_pdfium(self, slope, font_dir, tmp_path):
        """A zero-width combining mark in glyphless text keeps its place."""
        pdfium = pytest.importorskip('pypdfium2')
        if slope != 0.0:
            words = [("か\u3099ら", (300, 100, 330, 190)), ("男", (300, 200, 330, 230))]
        else:
            words = [("か\u3099ら", (100, 300, 190, 330)), ("男", (200, 300, 230, 330))]
        page = _rotated_line_page(words, slope)
        builtin_fonts = MultiFontManager(font_provider=BuiltinFontProvider(font_dir))
        output_path = self._render(page, builtin_fonts, tmp_path)
        text = pdfium.PdfDocument(output_path)[0].get_textpage().get_text_range()
        assert text.strip() == "か\u3099ら男"


class TestLineFontSize:
    """A line's font size must not be stretched by one tall word (#1778)."""

    @staticmethod
    def _page(second_line_metrics: str) -> str:
        # Two lines with the same text size. The second line's box is raised by
        # one tall word ("If"), like a capital touching a descender above it.
        return f"""<?xml version="1.0" encoding="UTF-8"?>
        <html xmlns="http://www.w3.org/1999/xhtml"><body>
         <div class='ocr_page' title='bbox 0 0 2550 3300; ppageno 0; scan_res 300 300'>
          <p class='ocr_par'>
          <span class='ocr_line' title="bbox 300 1000 2200 1060; baseline 0 -14; x_size 60; x_descenders 14; x_ascenders 14">
           <span class='ocrx_word' title='bbox 300 1000 700 1060'>principles</span>
          </span>
          <span class='ocr_line' title="bbox 300 1040 2200 1160; baseline 0 -14{second_line_metrics}">
           <span class='ocrx_word' title='bbox 420 1040 470 1146'>If</span>
           <span class='ocrx_word' title='bbox 540 1100 680 1146'>state</span>
          </span>
          </p>
         </div></body></html>"""

    @staticmethod
    def _font_sizes(hocr, multi_font_manager, tmp_path) -> list[float]:
        import pikepdf

        hocr_file = tmp_path / 'font_size.hocr'
        hocr_file.write_text(hocr, encoding='utf-8')
        output_path = tmp_path / 'font_size.pdf'
        Fpdf2PdfRenderer(
            page=HocrParser(hocr_file).parse(),
            dpi=300,
            multi_font_manager=multi_font_manager,
        ).render(output_path)
        with pikepdf.open(output_path) as pdf:
            return [
                float(operands[1])
                for operands, operator in pikepdf.parse_content_stream(pdf.pages[0])
                if str(operator) == 'Tf'
            ]

    def test_tall_word_does_not_stretch_line_font_size(
        self, multi_font_manager, tmp_path
    ):
        hocr = self._page("; x_size 60; x_descenders 14; x_ascenders 14")
        sizes = self._font_sizes(hocr, multi_font_manager, tmp_path)
        assert len(sizes) == 2
        assert sizes[1] == pytest.approx(sizes[0])

    def test_without_line_metrics_font_size_follows_box(
        self, multi_font_manager, tmp_path
    ):
        """No x_size, no cap: engines that do not report it behave as before."""
        sizes = self._font_sizes(self._page(""), multi_font_manager, tmp_path)
        assert len(sizes) == 2
        assert sizes[1] > 2 * sizes[0]

    def test_metrics_do_not_enlarge_a_small_box(self, multi_font_manager, tmp_path):
        """The metrics only cap the size: a box smaller than them wins."""
        hocr = self._page("; x_size 400; x_descenders 14; x_ascenders 14")
        sizes = self._font_sizes(hocr, multi_font_manager, tmp_path)
        without = self._font_sizes(self._page(""), multi_font_manager, tmp_path)
        assert sizes[1] == pytest.approx(without[1])

    def test_degenerate_metrics_are_ignored(self, multi_font_manager, tmp_path):
        """Metrics that leave less than a point above the baseline are no cap."""
        hocr = self._page("; x_size 10; x_descenders 9; x_ascenders 1")
        sizes = self._font_sizes(hocr, multi_font_manager, tmp_path)
        without = self._font_sizes(self._page(""), multi_font_manager, tmp_path)
        assert sizes[1] == pytest.approx(without[1])

    def test_slightly_tall_box_is_not_capped(self, multi_font_manager, tmp_path):
        """A box a little taller than the metrics is trusted, not capped.

        On short lines Tesseract's ascender estimate is a guess and often falls
        short of the real glyphs; only a box far taller than the metrics is
        evidence of a word reaching into another line.
        """
        hocr = self._page("; x_size 99; x_descenders 14; x_ascenders 14")
        sizes = self._font_sizes(hocr, multi_font_manager, tmp_path)
        without = self._font_sizes(self._page(""), multi_font_manager, tmp_path)
        assert sizes[1] == pytest.approx(without[1])

    @pytest.mark.parametrize('slope', [-0.04, -0.01, 0.01, 0.04])
    def test_sloped_line_font_size_excludes_rise(
        self, slope, multi_font_manager, tmp_path
    ):
        """A sloped line's box spans its rise as well as its text.

        Both lines' text reaches 46 pixels above the baseline. The sloped
        line's box is the hull of its slanted text, so the box top is where the
        baseline is highest: the right end of a rising line (negative slope in
        image coordinates), the left end of a falling one.
        """
        left, right, above, below = 300, 2200, 46, 14
        rise = slope * (right - left)
        baseline_left = 1146
        top = baseline_left + min(0.0, rise) - above
        bottom = baseline_left + max(0.0, rise) + below
        intercept = baseline_left - bottom
        hocr = f"""<?xml version="1.0" encoding="UTF-8"?>
        <html xmlns="http://www.w3.org/1999/xhtml"><body>
         <div class='ocr_page' title='bbox 0 0 2550 3300; ppageno 0; scan_res 300 300'>
          <p class='ocr_par'>
          <span class='ocr_line' title="bbox 300 1000 2200 1060; baseline 0 -14">
           <span class='ocrx_word' title='bbox 300 1000 700 1060'>principles</span>
          </span>
          <span class='ocr_line' title="bbox {left} {top:.0f} {right} {bottom:.0f}; baseline {slope} {intercept:.0f}">
           <span class='ocrx_word' title='bbox {left} {top:.0f} {right} {bottom:.0f}'>sloped</span>
          </span>
          </p>
         </div></body></html>"""
        sizes = self._font_sizes(hocr, multi_font_manager, tmp_path)
        assert len(sizes) == 2
        assert sizes[1] == pytest.approx(sizes[0], rel=0.02)

    def test_steep_slope_rotated_line_is_not_capped(self, multi_font_manager, tmp_path):
        """A line whose rotation is inferred from its slope keeps its box size.

        Its baseline is placed from the box on the assumption that the text
        fills it, so a smaller font would sit off the visible text.
        """
        import pikepdf

        def font_size(page) -> float:
            output_path = tmp_path / 'rotated.pdf'
            Fpdf2PdfRenderer(
                page=page, dpi=72, multi_font_manager=multi_font_manager
            ).render(output_path)
            with pikepdf.open(output_path) as pdf:
                return next(
                    float(operands[1])
                    for operands, operator in pikepdf.parse_content_stream(pdf.pages[0])
                    if str(operator) == 'Tf'
                )

        without = font_size(_rotated_line_page(VERTICAL_CJK_WORDS, 912.0))
        page = _rotated_line_page(VERTICAL_CJK_WORDS, 912.0)
        line = page.children[0]
        line.x_size = 12.0
        line.x_descenders = 2.0
        assert font_size(page) == pytest.approx(without)
