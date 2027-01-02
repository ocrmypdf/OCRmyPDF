# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Built-in plugin implementing OCR with RapidOCR.

RapidOCR runs PaddleOCR's PP-OCR detection, line orientation and recognition
models on ONNX Runtime. It is an optional dependency, installed with
``uv tool install 'ocrmypdf[rapidocr]'``, and is imported only when this
engine is selected, or to help Tesseract judge page orientation.

Usage:
    ocrmypdf --ocr-engine rapidocr input.pdf output.pdf

The bundled PP-OCRv6 recognition model reads Chinese, Japanese, English and
about fifty Latin-script languages. Other scripts (Korean, Cyrillic, Arabic,
Devanagari, Thai, Greek, Tamil, Telugu) use separate models that
RapidOCR downloads from ModelScope the first time they are needed, into its
own package directory, or into --rapidocr-model-dir (or
$OCRMYPDF_RAPIDOCR_MODEL_DIR) if given. RapidOCR loads one recognition model
at a time, so ``-l`` may only combine languages that the same model reads.

RapidOCR does not measure page orientation or skew. This engine measures
skew from the angle of the detected text lines. For orientation, the shape
of the line boxes shows whether the page is sideways, and PaddlePaddle's
PP-LCNet_x1_0_doc_ori page orientation model (Apache-2.0), downloaded on
first use, says which way; an upside down reading, or a sideways one the
model is unsure of, is confirmed by recognizing the longest lines both ways
up. A page that the model takes for upright is left alone, without detecting
its text. Without the model, orientation is judged by recognition alone,
which is slower.

RapidOCR's own text line angle classifier is never used. On documents it
turns long Latin lines and nearly every Cyrillic line upside down, and
recognition then returns junk with confident scores. Page orientation is
corrected by --rotate-pages instead; a line that is upside down on an
otherwise upright page is recognized poorly.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from PIL import Image
from pydantic import BaseModel, Field

from ocrmypdf import hookimpl
from ocrmypdf.cli import numeric
from ocrmypdf.exceptions import BadArgsError, MissingDependencyError
from ocrmypdf.hocrtransform import OcrElement
from ocrmypdf.pluginspec import OcrEngine, OrientationConfidence
from ocrmypdf.rapidocr.engine import (
    EngineConfig,
    PageImage,
    _create_engine,
    _get_engine,
    _import_rapidocr,
    _ocr,
    _orientation_by_recognition,
    _orientation_model,
    load_page_image,
    read_page,
)
from ocrmypdf.rapidocr.geometry import estimate_skew_angle
from ocrmypdf.rapidocr.languages import _LANGUAGE_MODELS, rec_model_for_languages
from ocrmypdf.rapidocr.models import (
    DOWNLOAD_COMMAND,
    download_orientation_model,
    rapidocr_models_dir,
)
from ocrmypdf.rapidocr.orientation import (
    MAX_MODEL_CONFIDENCE,
    ORIENTATION_MAX_SIDE_LEN,
    AxisVotes,
    PageAxis,
    axis_votes,
    combine_orientation,
    needs_recognition,
    page_axis,
)
from ocrmypdf.rapidocr.output import ocr_tree_to_hocr, ocr_tree_to_text

if TYPE_CHECKING:
    from ocrmypdf._options import OcrOptions

log = logging.getLogger(__name__)

DEFAULT_MAX_SIDE_LEN = 2000

#: Environment variable naming the directory to keep models in, used when
#: --rapidocr-model-dir is not given.
MODEL_DIR_ENV = 'OCRMYPDF_RAPIDOCR_MODEL_DIR'

# --------------------------------------------------------------------------
# Options


def _model_dir_from_env() -> Path | None:
    value = os.environ.get(MODEL_DIR_ENV)
    return Path(value) if value else None


class RapidOcrOptions(BaseModel):
    """Options specific to the RapidOCR engine."""

    max_side_len: Annotated[
        int,
        Field(
            ge=32,
            description="Downscale images whose longer side exceeds this many pixels",
        ),
    ] = DEFAULT_MAX_SIDE_LEN

    model_dir: Annotated[
        Path | None,
        Field(
            default_factory=_model_dir_from_env,
            description=(
                "Directory to keep RapidOCR's models and the page orientation "
                "model in, instead of RapidOCR's package directory"
            ),
        ),
    ]

    @classmethod
    def add_arguments_to_parser(cls, parser, namespace: str = 'rapidocr'):
        """Add RapidOCR-specific arguments to the argument parser."""
        group = parser.add_argument_group(
            "RapidOCR", "Advanced control of the RapidOCR engine"
        )
        group.add_argument(
            f'--{namespace}-max-side-len',
            type=numeric(int, 32),
            metavar='PIXELS',
            default=DEFAULT_MAX_SIDE_LEN,
            dest=f'{namespace}_max_side_len',
            help=(
                "RapidOCR downscales page images whose longer side exceeds this "
                "many pixels before detecting text. The default of 2000 reduces "
                "a 300 dpi Letter page to about 180 dpi. Larger values may "
                "recognize small print better, at the cost of speed."
            ),
        )
        group.add_argument(
            f'--{namespace}-model-dir',
            type=Path,
            metavar='DIR',
            default=None,
            dest=f'{namespace}_model_dir',
            help=(
                "Keep RapidOCR's models, and the page orientation model, in this "
                "directory instead of RapidOCR's package directory. Models found "
                "missing are downloaded into it. Useful when the package "
                "directory is read-only, or to share models between "
                f"installations. Defaults to ${MODEL_DIR_ENV} if set."
            ),
        )


def _engine_config(options: OcrOptions) -> EngineConfig:
    return EngineConfig(
        max_side_len=options.rapidocr.max_side_len,
        rec=rec_model_for_languages(options.languages),
        model_dir=options.rapidocr.model_dir,
    )


def _engine_for(options: OcrOptions) -> Any:
    return _get_engine(_engine_config(options))


class RapidOcrEngine(OcrEngine):
    """Implements OCR with RapidOCR."""

    @staticmethod
    def version() -> str:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version('rapidocr')
        except PackageNotFoundError:
            return "not installed"

    @staticmethod
    def creator_tag(options: OcrOptions) -> str:
        return f"OCRmyPDF fpdf2 + RapidOCR {RapidOcrEngine.version()}"

    def __str__(self) -> str:
        return f"RapidOCR {RapidOcrEngine.version()}"

    @staticmethod
    def confidence_profile() -> str:
        return 'rapidocr'

    @staticmethod
    def languages(options: OcrOptions | None) -> set[str]:
        return set(_LANGUAGE_MODELS)

    @staticmethod
    def get_orientation(input_file: Path, options: OcrOptions) -> OrientationConfidence:
        image = load_page_image(input_file).image
        model = _orientation_model(options.rapidocr.model_dir)
        direction = None if model is None else model(image)
        if direction is not None and direction.angle == 0:
            # Nothing turns a page that the model takes for upright, so skip the
            # text detection, which takes far longer than the model, and report
            # the page as if all its lines ran along it.
            log.debug(f"Orientation: {direction}")
            return combine_orientation(AxisVotes(along=1.0, sideways=0.0), direction)
        engine = _engine_for(options)
        max_side_len = min(options.rapidocr.max_side_len, ORIENTATION_MAX_SIDE_LEN)
        quads = _ocr(engine, image, max_side_len, rec=False).boxes
        votes = axis_votes(quads, image.size)
        if page_axis(votes) is PageAxis.UNCLEAR:
            log.debug(f"Orientation: {votes}; too few lines, or lines both ways")
            return OrientationConfidence(angle=0, confidence=0.0)
        if direction is None:
            return _orientation_by_recognition(engine, image, quads)
        recognition = None
        if needs_recognition(votes, direction):
            recognition = _orientation_by_recognition(engine, image, quads)
        result = combine_orientation(votes, direction, recognition)
        log.debug(f"Orientation: {votes}, {direction}, {recognition} -> {result}")
        return result

    @staticmethod
    def get_deskew(input_file: Path, options: OcrOptions) -> float:
        image = load_page_image(input_file).image
        result = _ocr(
            _engine_for(options), image, options.rapidocr.max_side_len, rec=False
        )
        return estimate_skew_angle(result.boxes)

    @staticmethod
    def supports_generate_ocr() -> bool:
        return True

    @staticmethod
    def detection_image(page: PageImage, options: OcrOptions) -> Image.Image | None:
        """An image of the page to detect and recognize text in, or None.

        By default RapidOCR reads the page image itself. A plugin that
        subclasses this engine can return a copy prepared for RapidOCR's text
        detector, the same size as the page image; text lines are still fitted
        to the ink of the page image.
        """
        return None

    @classmethod
    def generate_ocr(
        cls,
        input_file: Path,
        options: OcrOptions,
        page_number: int = 0,
    ) -> tuple[OcrElement, str]:
        page_image = load_page_image(input_file)
        page = read_page(
            page_image,
            _engine_config(options),
            language=options.languages[0] if options.languages else None,
            page_number=page_number,
            detect_image=cls.detection_image(page_image, options),
        )
        return page, ocr_tree_to_text(page)

    @classmethod
    def generate_hocr(
        cls,
        input_file: Path,
        output_hocr: Path,
        output_text: Path,
        options: OcrOptions,
    ) -> None:
        page, text = cls.generate_ocr(input_file, options)
        output_hocr.write_text(ocr_tree_to_hocr(page), encoding='utf-8')
        output_text.write_text(text, encoding='utf-8')

    @staticmethod
    def generate_pdf(
        input_file: Path,
        output_pdf: Path,
        output_text: Path,
        options: OcrOptions,
    ) -> None:
        raise NotImplementedError(
            "RapidOCR cannot generate PDFs directly. "
            "Use --pdf-renderer fpdf2 instead of sandwich mode."
        )


def quick_orientation(
    input_file: Path, options: OcrOptions
) -> OrientationConfidence | None:
    """Judge page orientation by the page orientation model alone.

    This takes a fraction of the time that either OCR engine needs, but the
    model takes some upright pages for turned ones, so another OCR engine that
    asks should confirm any turn.

    Returns:
        The model's judgement, or None if RapidOCR or the model is not available.
    """
    try:
        _import_rapidocr()
    except MissingDependencyError:
        return None
    model = _orientation_model(options.rapidocr.model_dir)
    if model is None:
        return None
    direction = model(load_page_image(input_file).image)
    return OrientationConfidence(
        angle=direction.angle, confidence=MAX_MODEL_CONFIDENCE * direction.certainty
    )


def orientation_by_lines(
    input_file: Path, options: OcrOptions
) -> OrientationConfidence:
    """Judge page orientation as RapidOcrEngine does, for another OCR engine.

    Lines are read both ways up with the bundled recognition model, whatever
    the language, so that no other model has to be downloaded.
    """
    try:
        return RapidOcrEngine.get_orientation(
            input_file, options.model_copy(update={'languages': ['eng']})
        )
    except MissingDependencyError as e:
        log.warning(f"Judging page orientation without RapidOCR. {e}")
        return OrientationConfidence(angle=0, confidence=0.0)


def _selected(options) -> bool:
    return getattr(options, 'ocr_engine', 'auto') == 'rapidocr'


@hookimpl
def register_options():
    """Register RapidOCR option model."""
    return {'rapidocr': RapidOcrOptions}


@hookimpl
def add_options(parser):
    RapidOcrOptions.add_arguments_to_parser(parser)


@hookimpl
def check_options(options):
    """Check that RapidOCR is installed and can serve the requested options."""
    if not _selected(options):
        return
    _import_rapidocr()
    if options.pdf_renderer == 'sandwich':
        raise BadArgsError(
            "--pdf-renderer sandwich is not supported by --ocr-engine rapidocr. "
            "Use --pdf-renderer fpdf2."
        )
    rec_model_for_languages(options.languages)
    model_dir = options.rapidocr.model_dir
    if model_dir is not None and model_dir.exists() and not model_dir.is_dir():
        raise BadArgsError(f"--rapidocr-model-dir {model_dir} is not a directory.")


@hookimpl
def get_ocr_engine(options):
    """Return RapidOcrEngine when --ocr-engine rapidocr is selected."""
    if options is not None and _selected(options):
        return RapidOcrEngine()
    return None


# --------------------------------------------------------------------------
# Downloading models in advance


def download_models(languages: Sequence[str], model_dir: Path | None = None) -> None:
    """Download the orientation model, and the models for the given languages.

    Languages read by the bundled recognition model need nothing more. A
    model_dir starts empty, though, so without languages, the bundled models
    are fetched into it.
    """
    print(f"Page orientation model: {download_orientation_model(model_dir)}")
    if model_dir is not None and not languages:
        languages = ['eng']
    for lang in languages:
        rec = rec_model_for_languages([lang])
        _create_engine(EngineConfig(DEFAULT_MAX_SIDE_LEN, rec, model_dir))
        print(
            f"{lang}: {rec.ocr_version} {rec.lang_type} recognition model "
            f"in {model_dir or rapidocr_models_dir()}"
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Download RapidOCR models in advance."""
    import argparse

    parser = argparse.ArgumentParser(
        prog=DOWNLOAD_COMMAND.removesuffix(' download'),
        description=(
            "Download models for OCRmyPDF's RapidOCR engine in advance, instead "
            "of on first use, for example while building a container image."
        ),
    )
    commands = parser.add_subparsers(dest='command', required=True)
    download = commands.add_parser(
        'download',
        help="Download the page orientation model and recognition models",
        description=(
            "Download the page orientation model, and the recognition models "
            "for the given languages, into RapidOCR's model directory, or the "
            "one given by --model-dir."
        ),
    )
    download.add_argument(
        '--model-dir',
        type=Path,
        metavar='DIR',
        default=_model_dir_from_env(),
        help=(
            "Download into this directory instead of RapidOCR's, for use with "
            f"ocrmypdf --rapidocr-model-dir. Defaults to ${MODEL_DIR_ENV} if set."
        ),
    )
    download.add_argument(
        'languages',
        nargs='*',
        metavar='LANGUAGE',
        help=(
            "Languages to download recognition models for, as given to -l, "
            "such as kor or rus+ukr. Languages read by the bundled model, "
            "including English, Chinese, Japanese and most Latin-script "
            "languages, need no download."
        ),
    )
    args = parser.parse_args(argv)
    languages = [lang for arg in args.languages for lang in arg.split('+') if lang]
    try:
        download_models(languages, args.model_dir)
    except (BadArgsError, MissingDependencyError) as e:
        print(e, file=sys.stderr)
        return e.exit_code
    return 0


if __name__ == '__main__':
    sys.exit(main())
