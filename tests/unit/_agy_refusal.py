"""A run its provider refused, for the tests of each path that records one (ADR-0045,
update of 2026-12-18).

:data:`BLOCKED_LINES` is the stream of a live agy attempt the content safety filter
blocked; :class:`AgyLinesBackend` reads a worker's lines as agy's, so a test's worker
can end in that refusal; :func:`settings_on_pool` gives real settings that put an
account on agy's ``3p`` quota pool, which the refusal is keyed on.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from claude_task_runner.backends.agy.stream import parse_lines as agy_parse_lines
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.config.schema import Settings
from claude_task_runner.runner.stream import StreamSummary

from .test_agy_routing import _settings as agy_settings

BLOCKED_LINES = (
    (Path(__file__).parent.parent / "fixtures" / "agy" / "content_filter_blocked.ndjson")
    .read_text()
    .splitlines()
)
"""The stream of a live agy attempt the provider's content filter blocked."""

BLOCKED_ERROR = (
    "agent executor error: generating and executing: A response attempt was blocked "
    "by content safety filters\nOutput retries exhausted after 4 attempts"
)
"""That stream's result error, word for word."""


class AgyLinesBackend(ClaudeBackend):
    """The claude backend reading its worker's lines as agy's, with no preparation of
    the account's files."""

    name = "agy"

    def prepare(self, request: Any) -> None:
        return None

    def parse_lines(
        self, lines: Iterable[str | bytes], *, summary: StreamSummary | None = None
    ) -> Iterator[Any]:
        return agy_parse_lines(lines, summary=summary)


def settings_on_pool(tmp_path: Path, account: str) -> Settings:
    """Settings of a queue with an agy login, whose ``3p`` pool account is named
    ``account``: :meth:`Settings.pool_of` gives ``"3p"`` for it."""
    settings = agy_settings(tmp_path)
    accounts = [
        a.model_copy(update={"name": account}) if a.pool == "3p" else a for a in settings.accounts
    ]
    renamed = settings.model_copy(update={"accounts": accounts})
    assert renamed.pool_of(account) == "3p"
    return renamed
