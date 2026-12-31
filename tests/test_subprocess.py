# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-FileCopyrightText: 2026 Karthik
# SPDX-License-Identifier: MPL-2.0

"""Unit tests for ocrmypdf.subprocess helpers."""

from __future__ import annotations

import pytest

from ocrmypdf.exceptions import MissingDependencyError
from ocrmypdf.subprocess import get_version


def test_version_check():
    with pytest.raises(MissingDependencyError):
        get_version('NOT_FOUND_UNLIKELY_ON_PATH')

    with pytest.raises(MissingDependencyError):
        get_version('sh', version_arg='-c')

    with pytest.raises(MissingDependencyError):
        get_version('echo')


def test_get_version_skips_leading_warning_lines(monkeypatch):
    """VeraPDF 1.30.0 prints JVM warnings before its version line."""
    from subprocess import CompletedProcess

    import ocrmypdf.subprocess as sp

    output = (
        "WARNING: Final field flavour has been mutated reflectively\n"
        "WARNING: Use --enable-final-field-mutation=ALL-UNNAMED to avoid this\n"
        "veraPDF 1.30.0\n"
        "Built: Wed Jun 03 13:29:00 PDT 2026\n"
    )

    def fake_run(args, **kwargs):
        return CompletedProcess(args, 0, stdout=output, stderr="")

    monkeypatch.setattr(sp, 'run', fake_run)
    version = get_version('verapdf', regex=r'veraPDF (\d+(\.\d+)*)')
    assert version == '1.30.0'


@pytest.mark.parametrize('returncode', [0, 1])
def test_polling_stderr_after_process_exit(monkeypatch, returncode):
    import subprocess
    import sys

    from ocrmypdf.subprocess import _run, run_polling_stderr

    def finished_process(*args, **kwargs):
        process = subprocess.Popen(*args, **kwargs)
        process.wait(timeout=10)
        return process

    monkeypatch.setattr(_run, 'Popen', finished_process)
    messages = []
    args = [
        sys.executable,
        '-c',
        f'import sys; sys.stderr.write("done\\n"); sys.exit({returncode})',
    ]
    if returncode:
        with pytest.raises(subprocess.CalledProcessError) as exc:
            run_polling_stderr(
                args,
                callback=messages.append,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
        assert exc.value.stderr == 'done\n'
    else:
        result = run_polling_stderr(
            args,
            callback=messages.append,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        assert result.stderr == 'done\n'
    assert messages == ['done\n']
