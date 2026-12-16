# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Model files that are downloaded when first needed."""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from ocrmypdf.exceptions import MissingDependencyError

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ModelFile:
    """A model file that is downloaded when first needed."""

    filename: str
    url: str
    size: int
    sha256: str


#: PP-LCNet_x1_0_doc_ori, PaddlePaddle's four-class document orientation
#: classifier from PaddleClas, exported to ONNX. Apache-2.0 licensed.
ORIENTATION_MODEL = ModelFile(
    filename='PP-LCNet_x1_0_doc_ori.onnx',
    url=(
        'https://huggingface.co/PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx/resolve/'
        '7330ab7039123e46af2dc03154b9969aa412c61d/inference.onnx'
    ),
    size=6_788_069,
    sha256='af9a0a4f317ff0709ce752067807f819cb15d883f8ecad89f28df1c6ee2d9c92',
)


#: Seconds to wait for the model download to respond.
DOWNLOAD_TIMEOUT = 30


DOWNLOAD_COMMAND = 'python -m ocrmypdf.builtin_plugins.rapidocr_ocr download'


def rapidocr_models_dir() -> Path | None:
    """Where RapidOCR keeps its models, or None if it is not installed."""
    import importlib.util

    spec = importlib.util.find_spec('rapidocr')
    if spec is None or spec.origin is None:
        return None
    return Path(spec.origin).parent / 'models'


def _user_cache_dir() -> Path:
    """OCRmyPDF's directory in the user's cache."""
    if sys.platform == 'win32' and (local := os.environ.get('LOCALAPPDATA')):
        return Path(local) / 'ocrmypdf' / 'Cache'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Caches' / 'ocrmypdf'
    xdg = os.environ.get('XDG_CACHE_HOME')
    return (Path(xdg) if xdg else Path.home() / '.cache') / 'ocrmypdf'


def orientation_model_dirs(model_dir: Path | None = None) -> list[Path]:
    """Where the orientation model is looked for, and stored, in that order.

    It is kept with RapidOCR's models, in model_dir if given, or in the user's
    cache if that directory cannot be written.
    """
    models_dir = model_dir if model_dir is not None else rapidocr_models_dir()
    dirs = [models_dir] if models_dir is not None else []
    return [*dirs, _user_cache_dir()]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _is_intact(path: Path, model: ModelFile) -> bool:
    try:
        return path.stat().st_size == model.size and _sha256(path) == model.sha256
    except OSError:
        return False


def find_orientation_model(model_dir: Path | None = None) -> Path | None:
    """Find a verified copy of the orientation model, if one is stored."""
    for directory in orientation_model_dirs(model_dir):
        path = directory / ORIENTATION_MODEL.filename
        if _is_intact(path, ORIENTATION_MODEL):
            return path
    return None


def _urlopen(url: str, timeout: float) -> Any:
    return urllib.request.urlopen(url, timeout=timeout)


def _download(model: ModelFile, out: BinaryIO, timeout: float) -> None:
    """Download a model file, and check its size and checksum."""
    digest = hashlib.sha256()
    size = 0
    try:
        with _urlopen(model.url, timeout) as response:
            while chunk := response.read(1 << 16):
                size += len(chunk)
                if size > model.size:
                    break
                digest.update(chunk)
                out.write(chunk)
    except OSError as e:  # including URLError, HTTPError and timeouts
        raise MissingDependencyError(
            f"Could not download the page orientation model from {model.url}: {e}"
        ) from e
    if size != model.size or digest.hexdigest() != model.sha256:
        raise MissingDependencyError(
            f"The page orientation model downloaded from {model.url} does not "
            "match its expected size and checksum."
        )


def download_orientation_model(
    model_dir: Path | None = None, *, timeout: float = DOWNLOAD_TIMEOUT
) -> Path:
    """Return the orientation model's path, downloading it if necessary.

    The download is checked against the model's size and SHA-256 checksum,
    and stored under a temporary name until complete, so that no damaged or
    partial file is ever found under the model's name.

    Raises:
        MissingDependencyError: The model could not be downloaded or stored.
    """
    found = find_orientation_model(model_dir)
    if found is not None:
        return found
    model = ORIENTATION_MODEL
    dirs = orientation_model_dirs(model_dir)
    for directory in dirs:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=f'.{model.filename}.', suffix='.part', dir=directory
            )
        except OSError:
            continue  # not writable; try the next directory
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, 'wb') as out:
                _download(model, out, timeout)
            # Temporary files are private; the model is not
            temp.chmod(0o644)
            target = directory / model.filename
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
        log.info(f"Downloaded the page orientation model to {target}")
        return target
    raise MissingDependencyError(
        "Could not store the page orientation model in any of: "
        + ', '.join(str(d) for d in dirs)
    )


#: The orientation model's path once found or downloaded, or None if it could
#: not be had, by model directory. Shared by all threads.
_orientation_model_paths: dict[Path | None, Path | None] = {}
_orientation_model_lock = threading.Lock()


def _orientation_model_path(model_dir: Path | None = None) -> Path | None:
    """Find or download the orientation model, once per process."""
    with _orientation_model_lock:
        if model_dir not in _orientation_model_paths:
            try:
                path = download_orientation_model(model_dir)
            except MissingDependencyError as e:
                log.warning(
                    f"{e} Judging page orientation by recognizing text instead, "
                    f"which is slower. To download the model in advance, run: "
                    f"{DOWNLOAD_COMMAND}"
                )
                path = None
            _orientation_model_paths[model_dir] = path
        return _orientation_model_paths[model_dir]
