# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Running RapidOCR on a page image."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache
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
    CLEAR_RECOGNITION,
    ORIENTATION_FIRST_LINES,
    ORIENTATION_MIN_LINES,
    DocOrientationModel,
    orientation_crops,
    orientation_from_scores,
    select_orientation_lines,
)
from ocrmypdf.rapidocr.stacks import _Lines, _Reading, split_stacked_cells
from ocrmypdf.rapidocr.words import word_confidences

#: Most text regions RapidOCR keeps on a page. Its default of 1000 drops the
#: rest, and since it finds them from the bottom of the page up, a dense
#: table of results lost its header rows.
MAX_TEXT_REGIONS = 100_000
#: RapidOCR's default least score of a line it keeps (Global.text_score),
#: for an engine that does not say.
DEFAULT_TEXT_SCORE = 0.5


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


@cache
def _word_box_calculator_class() -> type:
    """RapidOCR's word box calculator, giving each word its own confidence."""
    from rapidocr.cal_rec_boxes.main import CalRecBoxes
    from rapidocr.ch_ppocr_rec.typings import WordType

    class WordConfidenceCalRecBoxes(CalRecBoxes):
        def cal_ocr_word_box(
            self,
            rec_txt: str,
            bbox: Any,
            word_info: Any,
            return_single_char_box: bool = False,
        ) -> Any:
            contents, boxes, confs = super().cal_ocr_word_box(
                rec_txt, bbox, word_info, return_single_char_box
            )
            if not contents:
                return contents, boxes, confs
            # RapidOCR returns each character as a word unless the line is all
            # letters and digits
            per_char = return_single_char_box or not all(
                t is WordType.EN_NUM for t in word_info.word_types
            )
            try:
                scores = word_confidences(
                    rec_txt, word_info.words, word_info.confs, per_char=per_char
                )
            except ValueError:
                scores = []
            if len(scores) != len(contents):
                chars = [
                    float(c)
                    for ch, c in zip(rec_txt, word_info.confs, strict=False)
                    if not ch.isspace()
                ]
                line_mean = sum(chars) / len(chars) if chars else 0.0
                scores = [line_mean] * len(contents)
            return contents, boxes, scores

    return WordConfidenceCalRecBoxes


def word_box_calculator() -> Any:
    """A word box calculator for a RapidOCR instance.

    RapidOCR's own gives its words the wrong characters' confidences.
    """
    return _word_box_calculator_class()()


def _create_engine(config: EngineConfig) -> Any:
    rapidocr = _import_rapidocr()
    engine = rapidocr.RapidOCR(params=config.rapidocr_params(rapidocr))
    if hasattr(engine, 'cal_rec_boxes'):
        engine.cal_rec_boxes = word_box_calculator()
    # RapidOCR loads its models when first used, downloading any that are not
    # bundled. Load them now, so that a failed download is reported here.
    try:
        engine._load_det_model()
        engine._load_rec_model()
    except ModuleNotFoundError as e:
        raise MissingDependencyError(
            "The RapidOCR engine requires the rapidocr, onnxruntime and, to read "
            "Arabic script, python-bidi packages. " + INSTALL_HINT
        ) from e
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
    #: Quads of the boxes RapidOCR detected but discarded, for reading
    #: nothing or for scoring under text_score, when recognized
    discarded: Any = ()
    #: Least score of a line RapidOCR keeps
    text_score: float = DEFAULT_TEXT_SCORE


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
    text_score = _text_score(engine)
    discarded: Any = ()
    if rec:
        result, found = _run_keeping_discarded(engine, shrunk.image, text_score)
        if found is not None:
            discarded = found
    else:
        result = _run(engine, shrunk.image, rec=False)
    boxes = _boxes(result)
    if boxes is None:
        return _OcrResult(None, (), (), None, text_score=text_score)
    sx, sy = shrunk.scale_x, shrunk.scale_y
    word_results = getattr(result, 'word_results', None) if rec else None
    if sx != 1.0 or sy != 1.0:
        boxes = np.asarray(boxes, dtype=np.float64) * (sx, sy)
        if len(discarded):
            discarded = discarded * (sx, sy)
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
        discarded,
        text_score,
    )


def _text_score(engine: Any) -> float:
    """Least score of a line the engine keeps."""
    score = getattr(engine, 'text_score', None)
    return float(score) if isinstance(score, int | float) else DEFAULT_TEXT_SCORE


def _run_keeping_discarded(
    engine: Any, image: Image.Image, text_score: float
) -> tuple[Any, Any | None]:
    """Detect and recognize text; also find the boxes RapidOCR discarded.

    RapidOCR drops boxes that read nothing, or score under its text score,
    in build_final_output, the last of its steps. For this one call, that
    method is wrapped on the engine, which belongs to this thread, to copy
    its inputs: the boxes, in the pixels of RapidOCR's resized image, and
    their readings, still aligned. RapidOCR's own steps and result are
    unchanged. An engine without that step, such as a stand-in, is called as
    it is.

    Returns:
        RapidOCR's result, and the quads of the boxes it discarded, in the
        pixels of image; or None for the quads if they could not be found.
    """
    build = getattr(engine, 'build_final_output', None)
    if not callable(build):
        return _run(engine, image, rec=True), None
    found: list[Any] = []

    def build_keeping_discarded(*args: Any, **kwargs: Any) -> Any:
        discarded = _discarded(args, text_score)
        if discarded is not None:
            found.append(discarded)
        return build(*args, **kwargs)

    try:
        engine.build_final_output = build_keeping_discarded
    except AttributeError:
        return _run(engine, image, rec=True), None
    try:
        result = _run(engine, image, rec=True)
    finally:
        del engine.build_final_output
    return result, found[0] if found else None


def _discarded(args: tuple[Any, ...], text_score: float) -> Any | None:
    """The quads of the boxes build_final_output is about to discard.

    Args:
        args: The arguments of RapidOCR's build_final_output: the image as
            given, the detection, classification and recognition results,
            the crops, and the record of how the image was resized.
        text_score: Least score of a line RapidOCR keeps.

    Returns:
        The quads, in the pixels of the image as given, or None if RapidOCR's
        results are not as expected.
    """
    import numpy as np

    try:
        from rapidocr.utils.process_img import map_boxes_to_original

        ori_img, det_res, _cls_res, rec_res, _crops, op_record = args
        boxes, txts, scores = det_res.boxes, rec_res.txts, rec_res.scores
        if boxes is None or txts is None or scores is None:
            return None
        if not len(boxes) == len(txts) == len(scores):
            return None
        lost = [
            n
            for n, (text, score) in enumerate(zip(txts, scores, strict=True))
            if not str(text).strip() or float(score) < text_score
        ]
        # A copy, since RapidOCR maps its own boxes in place
        quads = np.array(boxes, dtype=np.float64)[lost].reshape(-1, 4, 2)
        if not lost:
            return quads
        ori_h, ori_w = ori_img.shape[:2]
        return np.asarray(map_boxes_to_original(quads, op_record, ori_h, ori_w))
    except (ImportError, AttributeError, TypeError, ValueError, KeyError, IndexError):
        return None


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
    found = OrientationConfidence(angle=0, confidence=0.0)
    for n in sorted({min(ORIENTATION_FIRST_LINES, len(crops)), len(crops)}):
        upright = _mean_rec_score(engine, [c.upright for c in crops[:n]])
        turned = _mean_rec_score(engine, [c.turned for c in crops[:n]])
        found = orientation_from_scores(
            selected.vertical, upright, turned, selected.axis_share
        )
        if found.confidence >= CLEAR_RECOGNITION:
            break
    return found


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
    reads as a line of vertical text, or reads so poorly that it discards
    it, is split into one line per cell, each read again upright.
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
        _Lines(
            result.boxes,
            result.txts,
            result.scores,
            result.word_results,
            discarded=result.discarded,
        ),
        grey if detect_image is None else np.asarray(detect_image.convert('L')),
        lambda crops: _recognize(engine, crops),
        text_score=result.text_score,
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
