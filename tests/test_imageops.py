# SPDX-FileCopyrightText: 2023 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import hypothesis.strategies as st
from hypothesis import given
from PIL import Image

from ocrmypdf.imageops import (
    _calculate_downsample,
    bytes_per_pixel,
    calculate_downsample,
    downsample_image,
    has_decoded_pixels,
)


def test_bytes_per_pixel():
    assert bytes_per_pixel('RGB') == 4
    assert bytes_per_pixel('RGBA') == 4
    assert bytes_per_pixel('LA') == 2
    assert bytes_per_pixel('L') == 1


def test_calculate_downsample():
    im = Image.new('RGB', (100, 100))
    assert calculate_downsample(im, max_size=(50, 50)) == (50, 50)
    assert calculate_downsample(im, max_pixels=2500) == (50, 50)
    assert calculate_downsample(im, max_bytes=10000) == (50, 50)
    assert calculate_downsample(im, max_bytes=100000) == (100, 100)


@given(
    st.one_of(st.just("RGB"), st.just('L')),
    st.integers(min_value=1, max_value=100000),
    st.integers(min_value=1, max_value=100000),
    st.integers(min_value=64, max_value=100000),
    st.integers(min_value=64, max_value=100000),
    st.integers(min_value=64 * 64, max_value=1000000),
)
def test_calculate_downsample_hypothesis(mode, im_w, im_h, max_x, max_y, max_bytes):
    result = _calculate_downsample(
        (im_w, im_h),
        bytes_per_pixel(mode),
        max_size=(max_x, max_y),
        max_bytes=max_bytes,
    )
    assert result[0] <= max_x
    assert result[1] <= max_y
    assert result[0] * result[1] * bytes_per_pixel(mode) <= max_bytes


def test_calculate_downsample_max_pixels_keeps_positive_dimensions():
    im_wide = Image.new('L', (10000, 10))
    im_wide.info['dpi'] = (300, 300)
    size_wide = calculate_downsample(im_wide, max_pixels=500)
    assert size_wide == (500, 1)
    assert downsample_image(im_wide, size_wide).size == (500, 1)

    im_tall = Image.new('L', (10, 10000))
    assert calculate_downsample(im_tall, max_pixels=500) == (1, 500)

    assert _calculate_downsample((11, 11), 1, max_pixels=1) == (1, 1)


@given(
    st.integers(min_value=1, max_value=100000),
    st.integers(min_value=1, max_value=100000),
    st.integers(min_value=1, max_value=1000000),
)
def test_calculate_downsample_max_pixels_hypothesis(im_w, im_h, max_pixels):
    w, h = _calculate_downsample((im_w, im_h), 1, max_pixels=max_pixels)
    assert w >= 1
    assert h >= 1
    assert w <= im_w
    assert h <= im_h
    assert w * h <= max_pixels


def test_downsample_image():
    im = Image.new('RGB', (100, 100))
    im.info['dpi'] = (300, 300)
    ds = downsample_image(im, (50, 50))
    assert ds.size == (50, 50)
    assert ds.info['dpi'] == (150, 150)


def test_has_decoded_pixels_tracks_pillow_lazy_load(resources):
    """Pin the private Pillow attribute has_decoded_pixels() depends on.

    If a future Pillow renames it, this fails loudly instead of the pipeline
    quietly deciding that no image ever needs to be written.
    """
    im = Image.open(resources / 'baiona.png')
    assert not has_decoded_pixels(im), "Image.open() must not decode"
    assert im.size and im.mode, "reading the header must not decode either"
    assert not has_decoded_pixels(im)
    im.load()
    assert has_decoded_pixels(im)


def test_has_decoded_pixels_true_for_images_made_in_memory():
    assert has_decoded_pixels(Image.new('L', (4, 4)))


def test_has_decoded_pixels_assumes_decoded_if_pillow_changes(monkeypatch):
    """A Pillow that drops the attribute must cost work, never correctness."""

    class Opaque:
        pass

    assert has_decoded_pixels(Opaque())  # type: ignore[arg-type]
