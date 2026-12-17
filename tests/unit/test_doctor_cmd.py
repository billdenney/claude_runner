"""The doctor command's human-readable report and its exit status, from known check results."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from claude_task_runner.cli import doctor_cmd
from claude_task_runner.doctor.checks import CheckResult, CheckStatus

PASS = CheckResult("alpha", CheckStatus.PASS, "all good")
WARN = CheckResult("beta", CheckStatus.WARN, "check this", "run beta --fix")
FAIL = CheckResult("gamma", CheckStatus.FAIL, "it broke", "first line\nsecond line")


def _results(monkeypatch: pytest.MonkeyPatch, *results: CheckResult) -> None:
    factories: list[Callable[[], CheckResult]] = [lambda r=r: r for r in results]  # type: ignore[misc]
    monkeypatch.setattr(doctor_cmd, "all_checks", lambda *args, **kwargs: factories)


def _run(tmp_path: Path, *args: str) -> Result:
    queue = tmp_path / "q"
    queue.mkdir(exist_ok=True)
    return CliRunner().invoke(doctor_cmd.app, ["--queue", str(queue), *args])


def test_each_result_is_a_line_with_its_status_word_and_a_failure_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _results(monkeypatch, PASS, WARN, FAIL)
    result = _run(tmp_path)
    assert result.exit_code == 1
    lines = result.stdout.splitlines()
    assert lines[1:] == [
        "",
        "  PASS alpha: all good",
        "  WARN beta: check this",
        "      run beta --fix",
        "  FAIL gamma: it broke",
        "      first line",
        "      second line",
    ]


def test_a_queue_path_longer_than_the_line_is_printed_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    deep = tmp_path / ("d" * 120)
    deep.mkdir()
    _results(monkeypatch, PASS)
    result = _run(deep)
    lines = result.stdout.splitlines()
    assert lines[0] == f"Queue: {(deep / 'q').resolve()}"
    assert lines[1:] == ["", "  PASS alpha: all good"]


def test_a_warning_alone_is_not_a_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _results(monkeypatch, PASS, WARN)
    result = _run(tmp_path)
    assert result.exit_code == 0
    assert "  WARN beta: check this" in result.stdout.splitlines()


def test_json_names_the_statuses_in_lower_case_and_exits_the_same(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _results(monkeypatch, PASS, WARN, FAIL)
    result = _run(tmp_path, "--json")
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert [(r["name"], r["status"]) for r in payload["results"]] == [
        ("alpha", "pass"),
        ("beta", "warn"),
        ("gamma", "fail"),
    ]
