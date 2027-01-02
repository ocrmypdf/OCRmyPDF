# SPDX-FileCopyrightText: 2024 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Internal options model for OCRmyPDF."""

from __future__ import annotations

import importlib
import json
import logging
import os
import shlex
import sys
import unicodedata
from collections.abc import Sequence
from enum import StrEnum
from io import IOBase
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ocrmypdf._defaults import DEFAULT_LANGUAGE, DEFAULT_ROTATE_PAGES_THRESHOLD
from ocrmypdf._iotarget import IOTarget
from ocrmypdf.exceptions import BadArgsError
from ocrmypdf.helpers import monotonic

# Import plugin option models - these will be available after plugins are loaded
# We'll use forward references and handle imports dynamically

log = logging.getLogger(__name__)

# Module-level registry for plugin option models
# This is populated by setup_plugin_infrastructure() after plugins are loaded
_plugin_option_models: dict[str, type[BaseModel]] = {}

PathOrIO = BinaryIO | IOBase | Path | str | bytes

OutputType = Literal['auto', 'pdfa', 'pdf', 'pdfa-1', 'pdfa-2', 'pdfa-3', 'none']

# 'hocr' and 'hocrdebug' are removed renderers that are still accepted here and
# redirected to 'fpdf2' later, by ValidationCoordinator.
PdfRenderer = Literal['auto', 'sandwich', 'fpdf2', 'hocr', 'hocrdebug']

Rasterizer = Literal['auto', 'ghostscript', 'pypdfium']

PdfaBackend = Literal['auto', 'ghostscript', 'internal']

ViewerPanel = Literal['none', 'outlines', 'thumbnails']


class ProcessingMode(StrEnum):
    """OCR processing mode for handling pages with existing text.

    This enum controls how OCRmyPDF handles pages that already contain text:

    - ``default``: Error if text is found (standard OCR behavior)
    - ``force``: Rasterize all content and run OCR regardless of existing text;
      hyperlinks (Link annotations) are kept
    - ``force_ocr_no_links``: Like ``force``, but also discard hyperlinks
    - ``skip``: Skip OCR on pages that already have text
    - ``redo``: Re-OCR pages, stripping old invisible text layer
    - ``strip``: Remove the invisible OCR text layer in place; do not OCR
    """

    default = 'default'
    force = 'force'
    force_ocr_no_links = 'force-ocr-no-links'
    skip = 'skip'
    redo = 'redo'
    # User-facing value is '--mode strip'; the member is named strip_text to
    # avoid shadowing str.strip on this str-based enum.
    strip_text = 'strip'


class TaggedPdfMode(StrEnum):
    """Control behavior when encountering a Tagged PDF.

    Tagged PDFs often indicate documents generated from office applications
    that may not need OCR. This enum controls how OCRmyPDF handles them:

    - ``default``: Error if ProcessingMode is default, otherwise warn
    - ``ignore``: Always warn but continue processing (never error)
    """

    default = 'default'
    ignore = 'ignore'


def _has_end_alias(ranges: str) -> bool:
    """Return True if the page range string uses the ``end`` alias."""
    return 'end' in ranges.lower()


def _resolve_page_token(token: str, total_pages: int | None) -> int:
    """Convert a single page-number token to a 1-based integer.

    The literal ``end`` (case-insensitive) is resolved to ``total_pages``. If
    ``total_pages`` is None, an error is raised.
    """
    if token.lower() == 'end':
        if total_pages is None:
            raise BadArgsError(
                "'end' was used in --pages but the total page count is not yet known"
            )
        return total_pages
    return int(token)


def _pages_from_ranges(ranges: str, total_pages: int | None = None) -> set[int]:
    """Convert page range string to set of 0-based page numbers.

    The token ``end`` (case-insensitive) is an alias for the last page of the
    document. It is resolved using ``total_pages``; if ``end`` appears in the
    string and ``total_pages`` is None, a :class:`BadArgsError` is raised.
    """
    pages: list[int] = []
    page_groups = ranges.replace(' ', '').split(',')
    for group in page_groups:
        if not group:
            continue
        try:
            start, end = group.split('-')
        except ValueError:
            try:
                pages.append(_resolve_page_token(group, total_pages) - 1)
            except ValueError:
                raise BadArgsError(f"invalid page number '{group}'") from None
        else:
            try:
                start_n = _resolve_page_token(start, total_pages)
                end_n = _resolve_page_token(end, total_pages)
                new_pages = list(range(start_n - 1, end_n))
                if not new_pages:
                    raise BadArgsError(
                        f"invalid page subrange '{start}-{end}'"
                    ) from None
                pages.extend(new_pages)
            except ValueError:
                raise BadArgsError(f"invalid page subrange '{group}'") from None

    if not pages:
        raise BadArgsError(
            f"The string of page ranges '{ranges}' did not contain any recognizable "
            f"page ranges."
        )

    if not monotonic(pages):
        log.warning(
            "List of pages to process contains duplicate pages, or pages that are "
            "out of order"
        )
    if any(page < 0 for page in pages):
        raise BadArgsError("pages refers to a page number less than 1")

    log.debug("OCRing only these pages: %s", pages)
    return set(pages)


def _register_plugin_models_by_path(plugin_models: dict[str, str]) -> None:
    """Register plugin option models given as ``{namespace: 'module:qualname'}``.

    Namespaces that are already registered are left alone. Models that cannot
    be imported are skipped; accessing their namespace will then fail with the
    usual error.
    """
    for namespace, path in plugin_models.items():
        if namespace in _plugin_option_models:
            continue
        module_name, _, qualname = path.partition(':')
        try:
            module = sys.modules.get(module_name) or importlib.import_module(
                module_name
            )
            obj: Any = module
            for part in qualname.split('.'):
                obj = getattr(obj, part)
        except (ImportError, AttributeError) as e:
            log.debug("Could not restore plugin option model %s: %s", path, e)
            continue
        _plugin_option_models[namespace] = obj


class OcrOptions(BaseModel):
    """Internal options model that can masquerade as argparse.Namespace.

    This model provides proper typing and validation while maintaining
    compatibility with existing code that expects argparse.Namespace behavior.
    """

    # I/O options
    input_file: PathOrIO
    output_file: PathOrIO
    sidecar: PathOrIO | None = None
    output_folder: Path | None = None
    work_folder: Path | None = None

    # Core OCR options
    languages: list[str] = Field(default_factory=lambda: [DEFAULT_LANGUAGE])
    output_type: OutputType = 'auto'
    pdfa_backend: PdfaBackend = 'auto'
    mode: ProcessingMode = ProcessingMode.default

    # Backward compatibility properties for force_ocr, skip_text, redo_ocr
    @property
    def force_ocr(self) -> bool:
        """Backward compatibility alias for a force mode (see is_force_mode)."""
        return self.is_force_mode

    @property
    def is_force_mode(self) -> bool:
        """True if the mode rasterizes all content (force or force-ocr-no-links)."""
        return self.mode in (ProcessingMode.force, ProcessingMode.force_ocr_no_links)

    @property
    def skip_text(self) -> bool:
        """Backward compatibility alias for mode == ProcessingMode.skip."""
        return self.mode == ProcessingMode.skip

    @property
    def redo_ocr(self) -> bool:
        """Backward compatibility alias for mode == ProcessingMode.redo."""
        return self.mode == ProcessingMode.redo

    # Job control
    jobs: Annotated[int | None, Field(ge=0, le=256)] = None
    use_threads: bool = True
    progress_bar: bool = True
    quiet: bool = False
    verbose: Annotated[int, Field(ge=0, le=2)] = 0
    keep_temporary_files: bool = False

    # Image processing
    image_dpi: int | None = None
    output_dpi: Annotated[int, Field(gt=0)] | None = None
    deskew: bool = False
    clean: bool = False
    clean_final: bool = False
    force_grayscale: bool = False
    rotate_pages: bool = False
    remove_background: bool = False
    remove_vectors: bool = False
    oversample: Annotated[int, Field(ge=0, le=5000)] = 0
    unpaper_args: list[str] | None = None

    # OCR behavior
    skip_big: float | None = None
    pages: str | set[int] | None = None  # Can be string or set after validation
    invalidate_digital_signatures: bool = False
    tagged_pdf_mode: TaggedPdfMode = TaggedPdfMode.default

    # Metadata
    title: str | None = None
    author: str | None = None
    subject: str | None = None
    keywords: str | None = None

    # Viewer preferences
    viewer_show_title: bool = False
    viewer_fit_window: bool = False
    viewer_panel: ViewerPanel | None = None

    # Optimization
    optimize: int = 1
    jpeg_quality: int | None = None
    png_quality: int | None = None

    # Deprecated compatibility alias for code that still uses the old field name
    @property
    def jpg_quality(self):
        """Deprecated compatibility alias for jpeg_quality."""
        return self.jpeg_quality

    @jpg_quality.setter
    def jpg_quality(self, value):
        """Deprecated compatibility alias for jpeg_quality."""
        self.jpeg_quality = value

    # Output behavior
    no_overwrite: bool = False

    # Advanced options
    max_image_mpixels: Annotated[float | None, Field(ge=0)] = None
    max_ocr_image_mpixels: Annotated[float | None, Field(gt=0)] = None
    pdf_renderer: PdfRenderer = 'auto'
    ocr_engine: str = 'auto'
    rasterizer: Rasterizer = 'auto'
    rotate_pages_threshold: Annotated[float, Field(ge=0, le=1000)] = (
        DEFAULT_ROTATE_PAGES_THRESHOLD
    )
    user_words: os.PathLike | None = None
    user_patterns: os.PathLike | None = None
    fast_web_view: float = 1.0
    continue_on_soft_render_error: bool | None = None

    # Tesseract options - also accessible via options.tesseract.<field>
    tesseract_config: list[str] = []
    tesseract_pagesegmode: int | None = None
    tesseract_oem: int | None = None
    tesseract_thresholding: int | None = None
    tesseract_timeout: float | None = None
    tesseract_non_ocr_timeout: float | None = None
    tesseract_downsample_above: int = 32767
    tesseract_downsample_large_images: bool | None = None

    # Ghostscript options - also accessible via options.ghostscript.<field>
    pdfa_image_compression: str | None = None
    color_conversion_strategy: str = "LeaveColorUnchanged"
    # Declared so that jpeg_quality, the optimizer's, is not used in its place
    ghostscript_jpeg_quality: int | None = None

    # Optimize/JBIG2 options - also accessible via options.optimize.<field>
    jbig2_threshold: float = 0.85

    # Plugin system
    plugins: Sequence[Path | str] | None = None

    # Store any extra attributes (for plugins and dynamic options)
    extra_attrs: dict[str, Any] = Field(
        default_factory=dict, exclude=True, alias='_extra_attrs'
    )

    @field_validator('languages')
    @classmethod
    def validate_languages(cls, v):
        """Ensure languages list is not empty."""
        if not v:
            return [DEFAULT_LANGUAGE]
        return v

    @field_validator('jobs')
    @classmethod
    def validate_jobs(cls, v):
        """Use all the CPU cores for 0, as for None."""
        return v or None

    @field_validator('title', 'author', 'keywords', 'subject')
    @classmethod
    def validate_metadata_unicode(cls, v):
        """Validate metadata strings don't contain unsupported Unicode characters."""
        if v is None:
            return v

        for char in v:
            if unicodedata.category(char) == 'Co' or ord(char) >= 0x10000:
                hexchar = hex(ord(char))[2:].upper()
                raise ValueError(
                    f"Metadata string contains unsupported Unicode character: "
                    f"{char} (U+{hexchar})"
                )
        return v

    @field_validator('pages')
    @classmethod
    def validate_pages_format(cls, v):
        """Convert page ranges string to set of page numbers.

        If the string uses the ``end`` alias, the original string is preserved
        so that resolution can happen later, once the document's page count is
        known.
        """
        if v is None:
            return v
        if isinstance(v, set):
            return v  # Already processed
        if _has_end_alias(v):
            # Defer resolution until total page count is known
            return v

        # Convert string ranges to set of page numbers
        return _pages_from_ranges(v)

    @field_validator('tesseract_thresholding', mode='before')
    @classmethod
    def validate_tesseract_thresholding(cls, v):
        """Accept thresholding method names (e.g. 'adaptive-otsu') as well as ints."""
        if not isinstance(v, str) or v.strip().isdigit():
            return v
        from ocrmypdf._exec.tesseract import TESSERACT_THRESHOLDING_METHODS

        try:
            return TESSERACT_THRESHOLDING_METHODS[v.lower()]
        except KeyError:
            valid = ', '.join(TESSERACT_THRESHOLDING_METHODS)
            raise ValueError(
                f"Invalid thresholding method '{v}'. Must be one of: {valid}"
            ) from None

    @field_validator('unpaper_args', mode='before')
    @classmethod
    def validate_unpaper_args(cls, v):
        """Normalize unpaper_args from string to list and validate security."""
        if v is None:
            return v
        if isinstance(v, str):
            v = shlex.split(v)
        if isinstance(v, list):
            if any(('/' in arg or arg == '.' or arg == '..') for arg in v):
                raise ValueError('No filenames allowed in --unpaper-args')
            return v
        raise ValueError(f'unpaper_args must be a string or list, got {type(v)}')

    @model_validator(mode='before')
    @classmethod
    def handle_special_cases(cls, data):
        """Handle special cases for API compatibility and legacy options."""
        if isinstance(data, dict):
            # For hOCR API, output_file might not be present
            if 'output_folder' in data and 'output_file' not in data:
                data['output_file'] = '/dev/null'  # Placeholder

            # Convert legacy boolean options (force_ocr, skip_text, redo_ocr) to mode
            force = data.pop('force_ocr', None)
            skip = data.pop('skip_text', None)
            redo = data.pop('redo_ocr', None)

            # Count how many legacy options are set to True
            legacy_set = [
                (force, ProcessingMode.force),
                (skip, ProcessingMode.skip),
                (redo, ProcessingMode.redo),
            ]
            legacy_true = [(val, mode) for val, mode in legacy_set if val]
            legacy_count = len(legacy_true)

            # Get current mode value (may be string or enum)
            current_mode = data.get('mode', ProcessingMode.default)
            if isinstance(current_mode, str):
                current_mode = ProcessingMode(current_mode)
            mode_is_set = current_mode != ProcessingMode.default

            if legacy_count > 1:
                raise ValueError(
                    "Choose only one of --force-ocr, --skip-text, --redo-ocr."
                )

            if legacy_count == 1:
                expected_mode = legacy_true[0][1]
                compatible_modes = {expected_mode}
                if expected_mode == ProcessingMode.force:
                    compatible_modes.add(ProcessingMode.force_ocr_no_links)
                if mode_is_set and current_mode not in compatible_modes:
                    legacy_flag = f"--{expected_mode.value.replace('_', '-')}-ocr"
                    raise ValueError(
                        f"Conflicting options: --mode {current_mode.value} "
                        f"cannot be used with {legacy_flag} or similar legacy flag."
                    )
                # Set mode from legacy option
                if not mode_is_set:
                    data['mode'] = expected_mode

        return data

    @model_validator(mode='after')
    def propagate_clean_final(self):
        """Cleaning the final image implies cleaning the image sent to OCR.

        This runs as an after-model validator rather than a field validator so
        that it also applies when clean_final is set by assignment, which
        validate_assignment=True routes back through here. The guard makes that
        re-entry terminate.
        """
        if self.clean_final and not self.clean:
            self.clean = True
        return self

    @model_validator(mode='after')
    def validate_redo_ocr_options(self):
        """Validate options compatible with redo mode."""
        if self.mode == ProcessingMode.redo and (
            self.deskew
            or self.clean_final
            or self.force_grayscale
            or self.remove_background
        ):
            raise ValueError(
                "--redo-ocr (or --mode redo) is not currently compatible with "
                "--deskew, --clean-final, --force-grayscale, and --remove-background"
            )
        return self

    @model_validator(mode='after')
    def validate_output_type_compatibility(self):
        """Validate output type is compatible with output file."""
        if self.output_type == 'none' and not (
            self.output_target.is_stdio or str(self.output_file) == os.devnull
        ):
            raise ValueError(
                "Since you specified `--output-type none`, the output file "
                f"{str(self.output_file)} cannot be produced. Set the output file to "
                f"`-` to suppress this message."
            )
        return self

    @property
    def input_target(self) -> IOTarget:
        """The input file option, resolved; ``'-'`` is standard input."""
        return IOTarget.source(self.input_file)

    @property
    def output_target(self) -> IOTarget:
        """The output file option, resolved; ``'-'`` is standard output."""
        return IOTarget.destination(self.output_file)

    @property
    def sidecar_target(self) -> IOTarget | None:
        """The sidecar option, resolved; ``'-'`` is standard output."""
        if self.sidecar is None:
            return None
        return IOTarget.destination(self.sidecar)

    @property
    def lossless_reconstruction(self):
        """Determine lossless_reconstruction based on other options."""
        lossless = not any(
            [
                self.deskew,
                self.clean_final,
                self.force_grayscale,
                self.is_force_mode,
                self.remove_background,
            ]
        )
        return lossless

    def model_dump_json_safe(self) -> str:
        """Serialize to JSON with special handling for non-serializable types."""
        # Create a copy of the model data for serialization
        data = self.model_dump()

        # Handle special types that don't serialize to JSON directly
        def _serialize_value(value):
            if isinstance(value, Path):
                return {'__type__': 'Path', 'value': str(value)}
            elif (
                isinstance(value, BinaryIO | IOBase)
                or hasattr(value, 'read')
                or hasattr(value, 'write')
            ):
                # Stream object - replace with placeholder
                return {'__type__': 'Stream', 'value': 'stream'}
            elif hasattr(value, '__class__') and 'Iterator' in value.__class__.__name__:
                # Handle Pydantic serialization iterators
                return {'__type__': 'Stream', 'value': 'stream'}
            elif isinstance(value, property):
                # Handle property objects that shouldn't be serialized
                return None
            elif isinstance(value, list | tuple):
                return [_serialize_value(item) for item in value]
            elif isinstance(value, set | frozenset):
                # e.g. pages, which validation turns into a set of page numbers
                return {'__type__': 'set', 'value': sorted(value)}
            elif isinstance(value, dict):
                return {k: _serialize_value(v) for k, v in value.items()}
            else:
                return value

        # Process all fields
        serializable_data = {}
        for key, value in data.items():
            serialized_value = _serialize_value(value)
            if serialized_value is not None:  # Skip None values from properties
                serializable_data[key] = serialized_value

        # Add extra_attrs, excluding plugin cache entries (they'll be recreated lazily)
        if self.extra_attrs:
            filtered_extra = {
                k: v
                for k, v in self.extra_attrs.items()
                if not k.startswith('_plugin_cache_')
            }
            if filtered_extra:
                serializable_data['_extra_attrs'] = _serialize_value(filtered_extra)

        # Plugin option models are recorded by import path so that a worker
        # process, which does not inherit the parent's registry, can resolve
        # plugin namespaces such as options.tesseract.
        plugin_models = {
            namespace: f'{model.__module__}:{model.__qualname__}'
            for namespace, model in _plugin_option_models.items()
        }
        if plugin_models:
            serializable_data['_plugin_models'] = plugin_models

        return json.dumps(serializable_data)

    @classmethod
    def model_validate_json_safe(cls, json_str: str) -> OcrOptions:
        """Reconstruct from JSON with special handling for non-serializable types."""
        data = json.loads(json_str)

        # Handle special types during deserialization
        def _deserialize_value(value):
            if isinstance(value, dict) and '__type__' in value:
                if value['__type__'] == 'Path':
                    return Path(value['value'])
                elif value['__type__'] == 'Stream':
                    # For streams, we'll use a placeholder string
                    return value['value']
                elif value['__type__'] == 'set':
                    return set(value['value'])
                else:
                    return value['value']
            elif isinstance(value, list):
                return [_deserialize_value(item) for item in value]
            elif isinstance(value, dict):
                return {k: _deserialize_value(v) for k, v in value.items()}
            else:
                return value

        # Process all fields
        deserialized_data = {}
        extra_attrs = {}

        plugin_models = data.pop('_plugin_models', None)
        if plugin_models:
            _register_plugin_models_by_path(plugin_models)

        for key, value in data.items():
            if key == '_extra_attrs':
                extra_attrs = _deserialize_value(value)
            else:
                deserialized_data[key] = _deserialize_value(value)

        # Create instance
        instance = cls(**deserialized_data)
        instance.extra_attrs = extra_attrs

        return instance

    model_config = ConfigDict(
        extra="forbid",  # Force use of extra_attrs for unknown fields
        arbitrary_types_allowed=True,  # Allow BinaryIO, Path, etc.
        validate_assignment=True,  # Validate on attribute assignment
    )

    @classmethod
    def register_plugin_models(cls, models: dict[str, type[BaseModel]]) -> None:
        """Register plugin option model classes for nested access.

        Args:
            models: Dictionary mapping namespace to model class
        """
        global _plugin_option_models
        _plugin_option_models.update(models)

    def __getstate__(self) -> dict[Any, Any]:
        state = super().__getstate__()
        # Model classes pickle by reference. Carrying them lets processes that
        # were not forked from the parent (spawn, forkserver) resolve plugin
        # namespaces after unpickling.
        state['_ocrmypdf_plugin_models'] = dict(_plugin_option_models)
        return state

    def __setstate__(self, state: dict[Any, Any]) -> None:
        state = dict(state)
        plugin_models = state.pop('_ocrmypdf_plugin_models', None)
        if plugin_models:
            for namespace, model in plugin_models.items():
                _plugin_option_models.setdefault(namespace, model)
        super().__setstate__(state)

    def _get_plugin_options(self, namespace: str) -> Any:
        """Get or create a plugin options instance for the given namespace.

        This method creates plugin option instances lazily from flat field values.

        Args:
            namespace: The plugin namespace (e.g., 'tesseract', 'optimize')

        Returns:
            An instance of the plugin's option model, or None if not registered
        """
        # Use extra_attrs to cache plugin option instances
        cache_key = f'_plugin_cache_{namespace}'
        if cache_key in self.extra_attrs:
            return self.extra_attrs[cache_key]

        if namespace not in _plugin_option_models:
            raise AttributeError(
                f"Plugin namespace '{namespace}' is not registered. "
                f"Ensure setup_plugin_infrastructure() was called."
            )

        model_class = _plugin_option_models[namespace]

        def _convert_value(value):
            """Convert value to be compatible with plugin model fields."""
            if isinstance(value, os.PathLike):
                return os.fspath(value)
            return value

        # Build kwargs from flat fields
        kwargs = {}
        for field_name in model_class.model_fields:
            # Try namespace_field pattern first (e.g., tesseract_timeout)
            flat_name = f"{namespace}_{field_name}"
            if flat_name in OcrOptions.model_fields:
                value = getattr(self, flat_name)
                if value is not None:
                    kwargs[field_name] = _convert_value(value)
            # Plugin-scoped fields that aren't in the central OcrOptions
            # registry: argparse stores them in extra_attrs under the
            # namespace_field name.
            elif flat_name in self.extra_attrs:
                value = self.extra_attrs[flat_name]
                if value is not None:
                    kwargs[field_name] = _convert_value(value)
            # Also check direct field name (for fields like jbig2_lossy)
            elif field_name in OcrOptions.model_fields:
                value = getattr(self, field_name)
                if value is not None:
                    kwargs[field_name] = _convert_value(value)
            # Check for special mappings
            # 'optimize' field maps to 'level' in OptimizeOptions
            elif (
                namespace == 'optimize'
                and field_name == 'level'
                and 'optimize' in OcrOptions.model_fields
            ):
                value = self.optimize
                if value is not None:
                    kwargs[field_name] = _convert_value(value)

        # Create and cache the plugin options instance
        instance = model_class(**kwargs)
        self.extra_attrs[cache_key] = instance
        return instance

    def __getattr__(self, name: str) -> Any:
        """Support dynamic access to plugin option namespaces.

        This allows accessing plugin options like:
            options.tesseract.timeout
            options.optimize.level

        Plugin models must be registered via register_plugin_models() for
        namespace access to work. Built-in plugins register their models
        during initialization.

        Args:
            name: Attribute name

        Returns:
            Plugin options instance if name is a registered namespace,
            otherwise raises AttributeError
        """
        # Check if this is a plugin namespace
        if name.startswith('_'):
            # Private attributes should not trigger plugin lookup
            raise AttributeError(
                f"'{type(self).__name__}' object has no attribute '{name}'"
            )

        # Try to get plugin options for this namespace
        if name in _plugin_option_models:
            return self._get_plugin_options(name)

        # Check extra_attrs
        if 'extra_attrs' in self.__dict__ and name in self.extra_attrs:
            return self.extra_attrs[name]

        raise AttributeError(
            f"'{type(self).__name__}' object has no attribute '{name}'"
        )
