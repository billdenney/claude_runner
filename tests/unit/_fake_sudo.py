"""``sudo -n -u <user>`` replaced by running the command here, as the test's own user.

The scripts the supervisor runs as another user (``sh -c 'find ...'``, the ``.claude.json`` read
and write) are real; only the identity is the test's. A test that wants ``sudo`` to refuse sets
``refuse``.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from typing import Any

import pytest

from claude_task_runner import as_user, claude_init


@dataclass
class FakeSudo:
    refuse: bool = False
    stderr: str = "sudo: a password is required"
    calls: list[tuple[str, list[str], bool]] = field(default_factory=list)

    def __call__(
        self,
        linux_user: str,
        argv: list[str],
        *,
        set_home: bool = False,
        input: str | None = None,
        timeout: float = 15,
        run: Any = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((linux_user, list(argv), set_home))
        if self.refuse:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=self.stderr)
        return subprocess.run(
            argv,
            input=input,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            cwd="/",
        )


def install(monkeypatch: pytest.MonkeyPatch, *, refuse: bool = False) -> FakeSudo:
    """Route every as-user command through a :class:`FakeSudo`, and make the supervisor
    ``alice`` so that any other ``linux_user`` is another user's."""
    from claude_task_runner.config import linux_user as linux_user_mod

    fake = FakeSudo(refuse=refuse)
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
    monkeypatch.setattr(as_user, "run_as_user", fake)
    monkeypatch.setattr(claude_init, "run_as_user", fake)
    return fake
