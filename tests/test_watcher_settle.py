# SPDX-FileCopyrightText: 2026 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import logging
import os

import pikepdf
import pytest

from ocrmypdf._watcher_settle import REPORT_INTERVAL, SettleChecker

SETTLE = 5
RETRIES = 3


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def checker(clock, caplog):
    caplog.set_level(logging.INFO, 'ocrmypdf-watcher')
    return SettleChecker(SETTLE, retry_seconds=1, retries=RETRIES, clock=clock)


@pytest.fixture
def pdf_bytes(resources, tmp_path):
    """Return a PDF that pikepdf can repair and open if its end is missing."""
    path = tmp_path / 'complete.pdf'
    with pikepdf.open(resources / 'multipage.pdf') as pdf:
        pdf.save(path, object_stream_mode=pikepdf.ObjectStreamMode.disable)
    return path.read_bytes()


def run(checker, clock, seconds):
    """Poll once a second, and return the first file that is ready."""
    for _ in range(seconds):
        clock.now += 1
        if settled := checker.next_ready():
            return settled
    return None


@pytest.fixture
def forbid_open(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("the file was opened before it settled")

    monkeypatch.setattr(pikepdf, 'open', fail)


def test_complete_file_waits_only_until_settled(
    checker, clock, tmp_path, pdf_bytes, caplog
):
    file = tmp_path / 'scan.pdf'
    file.write_bytes(pdf_bytes)
    checker.add(file)
    assert 'Waiting until it has not changed for 5 seconds' in caplog.text
    assert run(checker, clock, SETTLE - 1) is None
    settled = run(checker, clock, 1)
    assert settled is not None
    assert settled.path == file
    assert not settled.cut_off
    assert 'is complete' in caplog.text
    assert checker.next_ready() is None


def test_changing_file_is_not_opened(checker, clock, tmp_path, forbid_open, caplog):
    file = tmp_path / 'slow.pdf'
    file.write_bytes(b'%PDF-1.7')
    checker.add(file)
    for _ in range(20):
        with file.open('ab') as f:
            f.write(b'x' * 1000)
        assert run(checker, clock, SETTLE - 1) is None
    assert 'still being written' in caplog.text


def test_same_size_but_modified_is_not_settled(
    checker, clock, tmp_path, pdf_bytes, forbid_open
):
    """As when space for the whole file is reserved before it is copied."""
    file = tmp_path / 'preallocated.pdf'
    file.write_bytes(bytes(len(pdf_bytes)))
    checker.add(file)
    for n in range(1, 5):
        os.utime(file, ns=(n * 10**9, n * 10**9))
        assert run(checker, clock, SETTLE - 1) is None


def test_progress_messages_back_off(checker, clock, tmp_path, caplog):
    file = tmp_path / 'slow.pdf'
    file.write_bytes(b'%PDF-1.7')
    checker.add(file)
    for _ in range(int(REPORT_INTERVAL * 15)):
        with file.open('ab') as f:
            f.write(b'x')
        assert run(checker, clock, 1) is None
    assert 3 <= caplog.text.count('still being written') <= 5


def test_growth_after_a_pause_starts_over(checker, clock, tmp_path, pdf_bytes, caplog):
    file = tmp_path / 'paused.pdf'
    file.write_bytes(pdf_bytes[: len(pdf_bytes) // 2])
    checker.add(file)
    assert run(checker, clock, SETTLE + 2) is None
    assert 'looks incomplete or damaged' in caplog.text
    file.write_bytes(pdf_bytes)
    settled = run(checker, clock, SETTLE + 1)
    assert settled is not None
    assert not settled.cut_off
    assert 'still being written' in caplog.text


@pytest.mark.parametrize('damage', ['wrong offset', 'cut off'])
def test_damaged_file_is_used_after_retries(
    checker, clock, tmp_path, pdf_bytes, damage, caplog
):
    file = tmp_path / 'damaged.pdf'
    if damage == 'cut off':
        file.write_bytes(pdf_bytes[: len(pdf_bytes) // 2])
    else:
        file.write_bytes(pdf_bytes.replace(b'startxref\n', b'startxref\n9'))
    checker.add(file)
    # Retries after 1, 2 and 4 seconds
    assert run(checker, clock, SETTLE + 6) is None
    settled = run(checker, clock, 1)
    assert settled is not None
    assert settled.cut_off == (damage == 'cut off')
    assert [f'retry {n} of 3' in caplog.text for n in (1, 2, 3)] == [True] * 3
    assert ('original will be kept' in caplog.text) == settled.cut_off


@pytest.mark.parametrize(
    'content, message', [(b'', 'is empty'), (b'not a PDF', 'Gave up on')]
)
def test_unusable_file_is_left_until_it_changes(
    checker, clock, tmp_path, pdf_bytes, content, message, caplog
):
    file = tmp_path / 'placeholder.pdf'
    file.write_bytes(content)
    checker.add(file)
    assert run(checker, clock, 100) is None
    assert caplog.text.count(message) == 1
    file.write_bytes(pdf_bytes)
    assert run(checker, clock, SETTLE + 1) is not None


def test_slow_file_does_not_hold_up_others(checker, clock, tmp_path, pdf_bytes):
    slow, done = tmp_path / 'slow.pdf', tmp_path / 'done.pdf'
    slow.write_bytes(b'%PDF-1.7')
    done.write_bytes(pdf_bytes)
    checker.add(slow)
    checker.add(done)
    for _ in range(SETTLE):
        with slow.open('ab') as f:
            f.write(b'x')
        settled = run(checker, clock, 1)
    assert settled is not None
    assert settled.path == done


def test_removed_file_is_forgotten(checker, clock, tmp_path, caplog):
    file = tmp_path / 'gone.pdf'
    file.write_bytes(b'%PDF-1.7')
    checker.add(file)
    file.unlink()
    assert run(checker, clock, 2) is None
    assert caplog.text.count('was removed before it was processed') == 1


@pytest.mark.skipif(os.name == 'nt', reason="symlinks need privileges on Windows")
def test_file_replaced_by_symlink_is_ignored(
    checker, clock, tmp_path, pdf_bytes, caplog
):
    file, target = tmp_path / 'scan.pdf', tmp_path / 'target.pdf'
    file.write_bytes(pdf_bytes)
    target.write_bytes(pdf_bytes)
    checker.add(file)
    file.unlink()
    file.symlink_to(target)
    assert run(checker, clock, 20) is None
    assert 'no longer a regular file' in caplog.text


def test_encrypted_file_is_skipped_at_once(checker, clock, tmp_path, caplog):
    file = tmp_path / 'secret.pdf'
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(file, encryption=pikepdf.Encryption(owner='o', user='u'))
    checker.add(file)
    assert run(checker, clock, 100) is None
    assert caplog.text.count('password protected') == 1
    assert 'looks incomplete' not in caplog.text
