"""What a finished command said, read from both of its streams."""

from __future__ import annotations

import pytest

from claude_task_runner.process_output import said


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        ("", "", ""),
        (None, None, ""),
        ("out\n", "", "out"),
        ("", "err\n", "err"),
        ("out", "err", "err\nout"),
        ("Error: please sign in", "\n", "Error: please sign in"),
        ("Error: please sign in", "warning: slow\n", "warning: slow\nError: please sign in"),
        ("  padded  ", "   ", "padded"),
    ],
)
def test_each_stream_is_stripped_and_a_blank_one_is_left_out(
    stdout: str | None, stderr: str | None, expected: str
) -> None:
    assert said(stdout, stderr) == expected
