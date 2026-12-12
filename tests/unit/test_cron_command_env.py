"""The environment given to a command whose messages are matched."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from claude_task_runner.cron.command_env import c_locale_env


def test_lc_all_is_c_and_the_rest_of_the_environment_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANGUAGE", "de")
    monkeypatch.setenv("HOME", "/home/someone")
    env = c_locale_env()
    assert env["LC_ALL"] == "C"
    assert env["HOME"] == "/home/someone"
    assert env["LANGUAGE"] == "de"  # ignored by gettext once the locale is C


def test_it_adds_lc_all_when_there_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LC_ALL", raising=False)
    assert c_locale_env()["LC_ALL"] == "C"


def test_it_is_a_copy_that_leaves_this_process_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
    env = c_locale_env()
    env["EXTRA"] = "x"
    assert os.environ["LC_ALL"] == "fr_FR.UTF-8"
    assert "EXTRA" not in os.environ


def test_a_child_process_sees_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    out = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ['LC_ALL'])"],
        env=c_locale_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "C"
