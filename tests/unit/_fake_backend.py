"""A configurable backend for tests of the interface (ADR-0045).

:class:`RecordingBackend` is the ``claude`` backend under another name, with a
settable set of capabilities and a record of the argv requests it was asked to
build, so a test can register it through the entry-point group, point an account
at it, and see what the dispatcher asked of it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, ClassVar

from claude_task_runner.backends.base import Capabilities, SpawnRequest
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.capabilities import Capability


class RecordingBackend(ClaudeBackend):
    """``claude`` with another name, a chosen set of capabilities and a request log."""

    name: ClassVar[str] = "recording"
    data_egress: ClassVar[str] = "nobody"
    provides: ClassVar[frozenset[Capability]] = frozenset(Capability)

    def __init__(self) -> None:
        # Per instance: a list on the class would be one list for every test of the process,
        # and the first test to assert on it would depend on the ones that ran before.
        self.requests: list[SpawnRequest] = []

    def build_argv(self, request: SpawnRequest) -> list[str]:
        self.requests.append(request)
        return super().build_argv(request)

    def capabilities(self, config_dir: str, settings: Any) -> Capabilities:
        return Capabilities(
            provided=self.provides,
            refusals={c: "the test backend lacks it" for c in Capability if c not in self.provides},
        )

    def default_executable(self, settings: Any) -> str:
        return "recording-cli"


def fake_entry_point(
    name: str, cls: type, *, dist: str = "fake-dist", value: str | None = None
) -> Any:
    """What ``importlib.metadata`` hands the registry for one registered backend."""
    return SimpleNamespace(
        name=name,
        value=value if value is not None else f"{cls.__module__}:{cls.__qualname__}",
        dist=SimpleNamespace(name=dist),
    )
