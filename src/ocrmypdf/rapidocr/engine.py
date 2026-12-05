# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Running RapidOCR on a page image."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from ocrmypdf.exceptions import MissingDependencyError
from ocrmypdf.hocrtransform import OcrElement
from ocrmypdf.pluginspec import OrientationConfidence
from ocrmypdf.rapidocr.languages import RecModel
from ocrmypdf.rapidocr.layout import rapidocr_to_ocr_tree
from ocrmypdf.rapidocr.models import (
    DOWNLOAD_COMMAND,
    _orientation_model_path,
    rapidocr_models_dir,
)
from ocrmypdf.rapidocr.orientation import (
    ORIENTATION_MIN_LINES,
    DocOrientationModel,
    orientation_crops,
    orientation_from_scores,
    select_orientation_lines,
)
from ocrmypdf.rapidocr.stacks import _Lines, _Reading, split_stacked_cells

#: Most text regions RapidOCR keeps on a page. Its default of 1000 drops the
#: rest, and since it finds them from the bottom of the page up, a dense
#: table of results lost its header rows.
MAX_TEXT_REGIONS = 100_000


INSTALL_HINT = (
    "Install them with: uv tool install 'ocrmypdf[rapidocr]' "
    "(or, in a virtual environment, uv pip install 'ocrmypdf[rapidocr]' or "
    "pip install 'ocrmypdf[rapidocr]')"
)


def _import_rapidocr():
    try:
        import onnxruntime  # noqa: F401
        import rapidocr
    except ImportError as e:
        raise MissingDependencyError(
            "The RapidOCR engine requires the rapidocr and onnxruntime packages. "
            + INSTALL_HINT
        ) from e
    return rapidocr


def _model_load_errors() -> tuple[type[BaseException], ...]:
    """Exceptions that mean a model could not be downloaded or loaded.

    RapidOCR raises its own exception for HTTP errors, OSError for network
    and file system errors, and ONNX Runtime raises its own exceptions,
    which derive only from Exception, for damaged model files.
    """
    errors: list[type[BaseException]] = [OSError]
    try:
        from rapidocr.utils.download_file import DownloadFileException

        errors.append(DownloadFileException)
    except ImportError:
        pass
    try:
        from onnxruntime.capi import onnxruntime_pybind11_state as ort_state

        errors += [ort_state.Fail, ort_state.InvalidProtobuf, ort_state.NoSuchFile]
    except ImportError:
        pass
    return tuple(errors)


@dataclass(frozen=True, slots=True)
class EngineConfig:
    """What a RapidOCR instance is configured for."""

    max_side_len: int
    rec: RecModel
    model_dir: Path | None = None

    def rapidocr_params(self, rapidocr: Any) -> dict[str, Any]:
        """RapidOCR's ``params`` for this configuration."""
        params = {
            'Global.log_level': 'error',
            'Global.max_side_len': self.max_side_len,
            'Global.return_word_box': True,
            'Global.use_cls': False,
            'Det.max_candidates': MAX_TEXT_REGIONS,
            # OCRmyPDF runs one worker per core already
            'EngineConfig.onnxruntime.intra_op_num_threads': 1,
            'EngineConfig.onnxruntime.inter_op_num_threads': 1,
            'Rec.ocr_version': rapidocr.OCRVersion(self.rec.ocr_version),
            'Rec.model_type': rapidocr.ModelType(self.rec.model_type),
            'Rec.lang_type': rapidocr.LangRec(self.rec.lang_type),
        }
        if self.model_dir is not None:
            params['Global.model_root_dir'] = str(self.model_dir)
        return params


#: RapidOCR instances of the current thread, by configuration. A RapidOCR
#: instance keeps state between calls, so threads cannot share one; and
#: OCRmyPDF's worker threads must not take turns on one engine either. The
#: engines are released when their thread ends.
_thread_engines = threading.local()


def _get_engine(config: EngineConfig) -> Any:
    """Return the current thread's RapidOCR instance for a configuration."""
    engines: dict[EngineConfig, Any] | None = getattr(_thread_engines, 'engines', None)
    if engines is None:
        engines = _thread_engines.engines = {}
    if config not in engines:
        engines[config] = _create_engine(config)
    return engines[config]


def _orientation_model(model_dir: Path | None = None) -> DocOrientationModel | None:
    """Return the current thread's orientation model, or None if unavailable."""
    models: dict[Path, DocOrientationModel] | None = getattr(
        _thread_engines, 'orientation_models', None
    )
    if models is None:
        models = _thread_engines.orientation_models = {}
    path = _orientation_model_path(model_dir)
    if path is None:
        return None
    if path not in models:
        models[path] = DocOrientationModel(path)
    return models[path]


def _create_engine(config: EngineConfig) -> Any:
    rapidocr = _import_rapidocr()
    engine = rapidocr.RapidOCR(params=config.rapidocr_params(rapidocr))
    # RapidOCR loads its models when first used, downloading any that are not
    # bundled. Load them now, so that a failed download is reported here.
    try:
        engine._load_det_model()
        engine._load_rec_model()
    except _model_load_errors() as e:
        rec = config.rec
        if config.model_dir is None:
            missing = (
                "Models other than the bundled one download on first use "
                f"into {rapidocr_models_dir()}"
            )
        else:
            missing = f"Models download on first use into {config.model_dir}"
        raise MissingDependencyError(
            f"RapidOCR could not load its {rec.ocr_version} {rec.lang_type} "
            f"recognition model: {e}. {missing}, which needs network access "
            "and a writable directory. To download them in advance, run: "
            f"{DOWNLOAD_COMMAND} LANGUAGE"
        ) from e
    return engine


@dataclass(frozen=True, slots=True)
class PageImage:
    """A page image ready for RapidOCR, and its resolution."""

    image: Image.Image
    dpi: float


def load_page_image(input_file: Path) -> PageImage:
    """Load a page image, in grayscale or RGB, and its resolution."""
    with Image.open(input_file) as im:
        dpi_info = im.info.get('dpi', (300, 300))
        dpi = float(dpi_info[0] if isinstance(dpi_info, tuple) else dpi_info)
        if im.mode in ('1', 'L', 'I', 'I;16', 'F'):
            loaded = im.convert('L')
        else:
            loaded = im.convert('RGB')
    return PageImage(loaded, dpi)


@dataclass(frozen=True, slots=True)
class _Shrunk:
    """A page image shrunk to RapidOCR's longest side limit."""

    image: Image.Image
    #: Page image pixels per shrunk image pixel, across and down
    scale_x: float
    scale_y: float


def _shrink(image: Image.Image, max_side_len: int) -> _Shrunk:
    """Shrink an image whose longer side exceeds max_side_len to fit it.

    RapidOCR would shrink it anyway, but with interpolation that takes no
    account of the pixels between its samples. Shrinking a page rendered at
    400 dpi to 2000 pixels that way breaks up thin strokes, and RapidOCR
    then misses '<' and misreads digits. A Lanczos filter averages them in.
    """
    width, height = image.size
    longest = max(width, height)
    if longest <= max_side_len:
        return _Shrunk(image, 1.0, 1.0)
    factor = max_side_len / longest
    size = (max(1, round(width * factor)), max(1, round(height * factor)))
    return _Shrunk(
        image.resize(size, Image.Resampling.LANCZOS),
        width / size[0],
        height / size[1],
    )


@dataclass(frozen=True, slots=True)
class _OcrResult:
    """RapidOCR's findings on a page image, in that image's pixels."""

    #: Line quads, or None if no text was found
    boxes: Any
    txts: tuple[str, ...]
    scores: tuple[float, ...]
    #: Each line's (text, score, quad) word results, when recognized
    word_results: Sequence[Any] | None


def _scale_quad(quad: Any, scale_x: float, scale_y: float) -> Any:
    if quad is None:
        return None
    return [[float(x) * scale_x, float(y) * scale_y] for x, y in quad]


def _ocr(
    engine: Any, image: Image.Image, max_side_len: int, *, rec: bool
) -> _OcrResult:
    """Detect, and optionally recognize, text on a page image.

    The image is shrunk to max_side_len first; the results are returned in
    the pixels of the image as given.
    """
    import numpy as np

    shrunk = _shrink(image, max_side_len)
    result = _run(engine, shrunk.image, rec=rec)
    boxes = _boxes(result)
    if boxes is None:
        return _OcrResult(None, (), (), None)
    sx, sy = shrunk.scale_x, shrunk.scale_y
    word_results = getattr(result, 'word_results', None) if rec else None
    if sx != 1.0 or sy != 1.0:
        boxes = np.asarray(boxes, dtype=np.float64) * (sx, sy)
        if word_results:
            word_results = tuple(
                tuple(
                    (text, score, _scale_quad(quad, sx, sy))
                    for text, score, quad in line
                )
                for line in word_results
            )
    if not rec:
        return _OcrResult(boxes, (), (), None)
    return _OcrResult(
        boxes,
        tuple(str(t) for t in result.txts),
        tuple(float(s) for s in result.scores),
        word_results,
    )


def _run(engine: Any, image: Image.Image, *, rec: bool) -> Any:
    """Detect, and optionally recognize, text; return RapidOCR's result."""
    # RapidOCR keeps these flags between calls, so always pass all of them
    return engine(
        image,
        use_det=True,
        use_cls=False,
        use_rec=rec,
        return_word_box=rec,
    )


def _boxes(result: Any) -> Any:
    boxes = getattr(result, 'boxes', None)
    return None if boxes is None or len(boxes) == 0 else boxes


def _mean_rec_score(engine: Any, crops: list[Any]) -> float:
    """Mean recognition score of line crops (BGR image arrays)."""
    import numpy as np
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    recognizer = engine._load_rec_model()
    result = recognizer(TextRecInput(img=[np.ascontiguousarray(c) for c in crops]))
    scores = result.scores or ()
    return float(np.mean(scores)) if len(scores) else 0.0


def _recognize(engine: Any, crops: list[Any]) -> list[_Reading]:
    """Recognize line crops (BGR image arrays), one reading per crop."""
    import numpy as np
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    recognizer = engine._load_rec_model()
    result = recognizer(TextRecInput(img=[np.ascontiguousarray(c) for c in crops]))
    return [
        _Reading(str(text), float(score))
        for text, score in zip(result.txts or (), result.scores or (), strict=False)
    ]


def _orientation_by_recognition(
    engine: Any, image: Image.Image, quads: Any
) -> OrientationConfidence:
    """Judge orientation by recognizing the longest lines both ways up."""
    import numpy as np

    selected = select_orientation_lines(quads)
    if selected is None:
        return OrientationConfidence(angle=0, confidence=0.0)
    array = np.asarray(image.convert('RGB'))[:, :, ::-1]  # RapidOCR wants BGR
    crops = [
        orientation_crops(array, quads[i], selected.vertical) for i in selected.indices
    ]
    crops = [c for c in crops if c.upright.size]
    if len(crops) < ORIENTATION_MIN_LINES:
        return OrientationConfidence(angle=0, confidence=0.0)
    upright = _mean_rec_score(engine, [c.upright for c in crops])
    turned = _mean_rec_score(engine, [c.turned for c in crops])
    return orientation_from_scores(
        selected.vertical, upright, turned, selected.axis_share
    )


def read_page(
    page: PageImage,
    config: EngineConfig,
    *,
    language: str | None = None,
    page_number: int = 0,
    detect_image: Image.Image | None = None,
) -> OcrElement:
    """Read a page with RapidOCR, and fit its text lines to the page's ink.

    RapidOCR detects and recognizes text in detect_image instead of the page
    image, if it is given: a copy of the page the same size, prepared for the
    detector, for example with marks removed that it mistakes for text or
    that hide text from it. Text lines are fitted to the ink of the page image
    as given.

    A tall box over a narrow column of short table cells, which RapidOCR
    reads as a line of vertical text, is split into one line per cell, each
    read again upright.
    """
    import numpy as np

    image = page.image
    if detect_image is not None and detect_image.size != image.size:
        raise ValueError(
            f"detect_image is {detect_image.size}, the page image {image.size}"
        )
    engine = _get_engine(config)
    result = _ocr(
        engine,
        image if detect_image is None else detect_image,
        config.max_side_len,
        rec=True,
    )
    if result.boxes is None:
        return rapidocr_to_ocr_tree(
            None,
            None,
            None,
            None,
            width=image.width,
            height=image.height,
            dpi=page.dpi,
            language=language,
            page_number=page_number,
        )
    grey = np.asarray(image.convert('L'))
    lines = split_stacked_cells(
        _Lines(result.boxes, result.txts, result.scores, result.word_results),
        grey if detect_image is None else np.asarray(detect_image.convert('L')),
        lambda crops: _recognize(engine, crops),
    )
    return rapidocr_to_ocr_tree(
        lines.boxes,
        lines.txts,
        lines.scores,
        lines.word_results,
        width=image.width,
        height=image.height,
        dpi=page.dpi,
        language=language,
        page_number=page_number,
        image=grey,
    )
