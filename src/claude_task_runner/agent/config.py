"""The agent's own settings file (ADR-0048 section 1).

An agent does not read the queue's settings: it runs as a user of its own, on its own
host, and knows only how to reach the supervisor, who it is, and how to run its
workers. ``claude-task-runner agent run --config <file>`` reads a TOML of this shape::

    name = "picasso-agy"
    supervisor = "127.0.0.1:8443"
    pins = ["<sha256 of the supervisor's certificate>"]
    key_file = "/etc/claude-task-runner-agent/agent.key"
    journal_dir = "/var/lib/claude-task-runner-agent"
    worker_user = "agy-worker"
    workspace_root = "/srv/agy-work"
    runs_dir = "/srv/agy-work/.ctr-runs"
    accounts = ["agy1"]
    slots = 2

    [push]
    remotes = ["git@github.com:org/repo.git"]
    branches = ["claude/*"]
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from claude_task_runner.agent.client import normalize_pin
from claude_task_runner.config.schema import ACCOUNT_NAME_RE, LINUX_USER_RE


class AgentConfigError(ValueError):
    """The agent's settings file cannot be read or is not valid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class PushSettings(_Strict):
    """Where the agent may push a worker's branch, with its own credentials (section 6)."""

    remotes: list[str] = Field(default_factory=list)
    """The remote URLs the agent pushes to. A workspace whose ``origin`` is not one of
    them is not pushed (``push`` reported ``failed``). Empty: the agent pushes nothing."""

    branches: list[str] = Field(default_factory=lambda: ["claude/*"])
    """``fnmatch`` patterns of the branch names the agent pushes. A worker that leaves
    another branch checked out is not pushed."""


class AgentConfig(_Strict):
    """The agent's settings; see the module docstring."""

    name: str
    supervisor: str
    """``host:port`` of the supervisor's ``[agent_api]`` listener."""
    pins: list[str] = Field(min_length=1, max_length=2)
    """The SHA-256 of the supervisor's certificate (two during a rotation)."""
    key_file: Path
    """The agent's key, readable by the agent's user only."""
    journal_dir: Path
    """Persistent storage for the journal and the workers' logs (not a tmpfs)."""
    worker_user: str
    """The Linux user the workers run as, through ``sudo -n -u``."""
    workspace_root: Path
    """The directory every workspace is under. The agent removes a stale lease's
    workspace only there."""
    runs_dir: Path
    """Where each worker's run directory is made, as the worker user: its output, its
    exit status and its push bundle. The worker user owns it and the agent's user must
    be able to read it (a group both share, mode 2750)."""
    accounts: list[str] = Field(min_length=1)
    slots: int = Field(default=1, ge=1, le=64)
    push: PushSettings = Field(default_factory=PushSettings)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not ACCOUNT_NAME_RE.match(value):
            raise ValueError(f"agent name {value!r} must match {ACCOUNT_NAME_RE.pattern!r}")
        return value

    @field_validator("worker_user")
    @classmethod
    def _check_user(cls, value: str) -> str:
        if not LINUX_USER_RE.fullmatch(value):
            raise ValueError(f"worker_user {value!r} is not a Linux user name")
        return value

    @field_validator("pins")
    @classmethod
    def _check_pins(cls, value: list[str]) -> list[str]:
        return [normalize_pin(pin) for pin in value]

    @field_validator("supervisor")
    @classmethod
    def _check_supervisor(cls, value: str) -> str:
        host, sep, port = value.rpartition(":")
        if not sep or not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError(f"supervisor {value!r} must be host:port")
        return value

    @field_validator("journal_dir", "workspace_root", "runs_dir", "key_file")
    @classmethod
    def _check_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError(f"{value} must be an absolute path")
        return value

    @property
    def host(self) -> str:
        return self.supervisor.rpartition(":")[0].strip("[]")

    @property
    def port(self) -> int:
        return int(self.supervisor.rpartition(":")[2])


def load_agent_config(path: Path) -> AgentConfig:
    """Read and validate the agent's settings file."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AgentConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise AgentConfigError(f"invalid TOML in {path}: {exc}") from exc
    try:
        return AgentConfig.model_validate(data)
    except ValidationError as exc:
        raise AgentConfigError(f"{path}: {exc}") from exc
