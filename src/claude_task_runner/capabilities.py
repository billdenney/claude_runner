"""What a task needs from the backend that runs it (ADR-0045).

A backend reports the capabilities it can honour for an account, and a task
names the ones it needs. The dispatcher refuses a task to a backend that
lacks one, with a typed reason, instead of running it degraded. This module
holds only the registry and its error, so the task schema and the backends can
both import it.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum


class Capability(StrEnum):
    """One thing a backend may or may not be able to give a worker."""

    SKILLS = "skills"
    """The packaged agent skills (the sidecar protocol among them) load for the worker."""

    GIT_GUARD = "git_guard"
    """A refusal of the git, gh and glab commands the operator forbids (no rebase,
    amend, force-push, squash, or write to GitHub or GitLab) is enforced on the
    worker's shell commands."""


DEFAULT_CAPABILITIES: tuple[Capability, ...] = tuple(Capability)
"""What a task needs when it does not say: everything. Every queue task works in
a git worktree and may commit and push, and the agent skills carry the sidecar
protocol, so a backend that cannot give one is refused unless the task says it
does not need it."""


class UnknownCapability(ValueError):
    """A capability name that is not in :class:`Capability`."""

    def __init__(self, name: object) -> None:
        self.name = name
        known = ", ".join(c.value for c in Capability)
        super().__init__(f"unknown capability {name!r}; the capabilities are: {known}")


def parse_capabilities(names: Iterable[object]) -> list[Capability]:
    """``names`` as capabilities, in order and without repeats.

    Raises :class:`UnknownCapability` for a name outside the registry, and for
    anything that is not text.
    """
    parsed: list[Capability] = []
    for name in names:
        if not isinstance(name, str):
            raise UnknownCapability(name)
        try:
            capability = Capability(name)
        except ValueError:
            raise UnknownCapability(name) from None
        if capability not in parsed:
            parsed.append(capability)
    return parsed
