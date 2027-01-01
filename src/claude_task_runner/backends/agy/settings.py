"""The ``[backends.agy]`` table and the models ``agy`` serves (ADR-0045)."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from claude_task_runner.config.paths import expand_task_path, render_task_template

SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
"""A skill is one directory of the skills source, and ``agy`` loads one directory per skill
under ``.agents/skills``: a name with a slash or ``..`` names a place outside it."""

AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
"""The names ``agy --effort`` accepts. Which of them a model has is the model's."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


class AgyModelRow(_Strict):
    """One model a task may name, and how ``agy`` serves it."""

    agy_model: str = Field(min_length=1)
    """The ``agy --model`` id. The bare id, not a ``-low``/``-high`` one: the effort
    is passed as ``--effort``, and ``agy`` refuses both together."""
    pool: str = Field(min_length=1)
    """The quota pool the model draws on: the prefix of its bucket ids in
    ``agy usage`` (``gemini``, ``3p``)."""
    efforts: list[str] = Field(min_length=1)
    """The efforts ``agy`` serves this model at."""
    effort_map: dict[str, str] = Field(default_factory=dict)
    """A task effort that is not in ``efforts`` and the one to run it at instead.
    Empty by default: a task that asks for an effort the model lacks is refused,
    never run at another. An entry is the operator's explicit choice."""

    @model_validator(mode="after")
    def _check_efforts(self) -> AgyModelRow:
        for effort in (*self.efforts, *self.effort_map, *self.effort_map.values()):
            if effort not in AGY_EFFORTS:
                raise ValueError(f"effort {effort!r} is not one of {', '.join(AGY_EFFORTS)}")
        for task_effort, applied in self.effort_map.items():
            if applied not in self.efforts:
                raise ValueError(
                    f"effort_map maps {task_effort!r} to {applied!r}, which the model does not "
                    f"serve (it serves {', '.join(self.efforts)})"
                )
            if task_effort in self.efforts:
                raise ValueError(f"effort_map maps {task_effort!r}, which the model already serves")
        return self


DEFAULT_MODELS: dict[str, AgyModelRow] = {
    "claude-opus-5-5": AgyModelRow(
        agy_model="claude-opus-5-5", pool="3p", efforts=["low", "medium", "high"]
    ),
    "claude-sonnet-5-5": AgyModelRow(
        agy_model="claude-sonnet-5-5", pool="3p", efforts=["low", "medium", "high"]
    ),
    "gemini-4-neon": AgyModelRow(
        agy_model="gemini-4-neon", pool="gemini", efforts=["low", "medium", "high", "xhigh"]
    ),
    "gemini-4-hydrogen": AgyModelRow(
        agy_model="gemini-4-hydrogen", pool="gemini", efforts=["low", "medium", "high", "xhigh"]
    ),
    "gemini-4-carbon": AgyModelRow(
        agy_model="gemini-4-carbon", pool="gemini", efforts=["low", "medium", "high"]
    ),
}
"""What ``agy models`` and ``agy --model <bare id> --effort <level>`` served on
2026-12-12 (agy 1.5.29): the Claude models and the Gemini models that take an
effort. ``[backends.agy.models.<name>]`` adds to or replaces a row; the doctor
checks the rows against ``agy models``."""

DEFAULT_SKILLS = ("agent-stop-and-ask", "agent-bash-patterns")
"""The skills a worker needs: the sidecar protocol and the long-command patterns."""

DEFAULT_ALLOW_COMMANDS = ("git", "Rscript", "R", "make")
"""The shell commands the worker may run: the ``agy`` form of the four ``claude``
gets (``Bash(git *)``, ``Bash(Rscript *)``, ``Bash(R *)``, ``Bash(make *)``)."""

DEFAULT_GUARD_ALLOWED_TOOLS = (
    "run_command",
    "command_status",
    "read_file",
    "view_file",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "sed_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "wait",
    "wait_5_seconds",
    "finish",
)
"""The tool names the guard lets through; every other tool, including any ``agy``
adds later, is denied. Only ``run_command`` and ``write_file`` are confirmed as
the names a hook sees (``tests/live``); the rest are the file, search and
shell-control tools the worker needs, and the live test reports any the hook sees
under another name."""

DEFAULT_CLAUDE_TOOLS: dict[str, tuple[str, ...]] = {
    "Read": ("read_file", "view_file", "list_dir"),
    "Grep": ("grep_search",),
    "Glob": ("find_by_name", "list_dir"),
    "Edit": ("edit_file", "replace_file_content", "multi_replace_file_content", "sed_file"),
    "Write": ("write_file",),
    "Bash": ("run_command", "command_status"),
    "WebFetch": (),
    "AskUserQuestion": (),
}
"""What each Claude Code tool name in a task's ``allowed_tools`` grants an ``agy`` worker:
the ``agy`` tools that do the same job. Claude's ``--allowedTools`` pre-approves tools
and does not restrict them, and so does this: a task's grants are added to the worker's
own, and the guard still judges every call.

``WebFetch`` grants nothing: ``agy``'s ``read_url_content`` needs a ``read_url(<domain>)``
grant per domain, and the guard has no rules for its arguments (a worker with ``Bash``
can fetch with ``curl``, which the guard judges). ``AskUserQuestion`` has no meaning in a
headless run, for ``claude`` as well."""

TOOL_PERMISSION_RULES: dict[str, tuple[str, ...]] = {"run_command": ("command(*)",)}
"""The ``permissions.allow`` rules an ``agy`` tool needs before a headless worker may use
it. ``run_command`` asks for a ``command(<target>)`` grant for every command, and
``command(*)`` grants any (verified against ``agy`` 1.5.29: ``python3`` ran under it and
was denied under ``command(git)``). The file and search tools need none under
``--mode accept-edits``, so granting them adds no rule: the mapping is the statement that
the tool is available."""


class UnmappedClaudeTools(LookupError):
    """``allowed_tools`` names a Claude Code tool that ``[backends.agy].claude_tools`` has
    no row for."""

    def __init__(self, names: list[str]) -> None:
        self.names = names
        super().__init__(f"no [backends.agy].claude_tools row for {', '.join(names)}")


class AgySettings(_Strict):
    """``[backends.agy]``."""

    enabled: bool = False
    """``agy`` sends the prompt and the files its tools read to Google. It is off
    until the operator turns it on."""
    executable: str = "agy"
    """The ``agy`` binary."""
    git_guard: str = ""
    """The operator's ``git-guard.sh`` (claude-setup's ``bin/git-guard.sh``). The
    guard's rules live there and nowhere else; the adapter only runs it in its
    ``--headless`` mode. It is copied, read-only, into the account's hook root. Empty
    means no guard is configured, and ``agy`` then refuses every task that needs
    ``git_guard``, which is every task by default."""
    state_dir: str = "/var/lib/claude_task_runner/agy"
    """Where the per-account hook roots are built, one directory per account. It is
    owned by the operator, outside every home, and readable but not writable by the
    ``agy`` user: the hook roots must be something the worker cannot change, so the
    default is not under ``~``, which the worker's user cannot enter."""
    commit_trailer: str = ""
    """The ``Co-Authored-By`` value every commit an ``agy`` worker makes carries, for
    example ``Gemini 4 Neon <noreply@google.com>``. Empty means no trailer, which is
    what the backend did before: an ``agy`` worker commits with the operator's git
    identity and writes no trailer of its own, so its work is indistinguishable in the
    history from the operator's (1,176 of nlmixr2lib's 10,431 model files on
    2027-01-01). A ``commit.template`` cannot fix that -- ``git commit -m`` ignores it,
    and an agent always commits with ``-m`` -- so the trailer is added by a
    ``prepare-commit-msg`` hook in the account's read-only hook root, which runs for
    ``-m`` as well as for an editor message. Set it to the model the account's pool
    serves; ``agy_commit_trailer`` in the doctor reports a value that names no model
    the account serves, so it cannot quietly go stale when the pool's model changes."""

    @field_validator("commit_trailer")
    @classmethod
    def _commit_trailer_is_one_line(cls, value: str) -> str:
        """A trailer is one line of a commit message. A newline in it would end the
        trailer and write the rest of the value as message text, and a value that is
        only whitespace would write an empty trailer; both are refused when the
        settings load rather than in a commit nobody reads again."""
        if value and not value.strip():
            raise ValueError("commit_trailer: it is only whitespace")
        if any(c in value for c in "\r\n"):
            raise ValueError("commit_trailer: it holds a line break; a trailer is one line")
        return value.strip()

    workspace_template: str = ""
    """Where an ``agy`` worker runs each task, ``{task_id}`` substituted (for example
    ``/srv/agy-work/{task_id}``), in place of the task's ``working_dir``: the hooks get
    it as ``TASK_WORKING_DIR``, and the pre-dispatch hook makes the clone there. A
    task's own ``working_dir`` is normally a worktree of the operator's repository,
    which an ``agy`` worker may not run in. Empty: the task's ``working_dir``."""

    @field_validator("workspace_template")
    @classmethod
    def _workspace_template_renders(cls, value: str) -> str:
        """A template with another placeholder, or one that does not name an absolute
        path, is refused when the settings load, not at its first dispatch."""
        try:
            rendered = workspace_for(value, "t")
        except ValueError as exc:
            raise ValueError(f"workspace_template: {exc}") from exc
        if rendered is not None and not rendered.is_absolute():
            raise ValueError(f"workspace_template: {value!r} is not an absolute path")
        return value

    guard_python: str = "/usr/bin/python3"
    """The interpreter the hook runs the guard with, as the ``agy`` user: a system
    one, since that user cannot run the operator's own."""
    guard_bash: str = "/bin/bash"
    """The ``bash`` the guard runs ``git-guard.sh`` with."""
    read_roots: list[str] = Field(default_factory=list)
    """Directories the guard lets the read tools read besides the workspace and the
    directories added to it."""
    write_roots: list[str] = Field(default_factory=list)
    """Directories the queue's tasks write to outside the workspace and the sidecar
    directory, such as each ``reports`` directory the prompts name. The doctor's
    ``agy_access`` check writes a file in each as the ``agy`` user and checks the default
    ACL that lets the supervisor and the worker share what is made there. It grants
    nothing: the Unix permissions on each directory do."""
    root_retention_s: int = Field(default=7 * 86400, ge=60)
    """A hook root other than the current one is removed once it is this old."""
    unreadable_paths: list[str] = Field(
        default_factory=lambda: [
            "~/.claude*/.credentials.json",
            "~/.claude*/oauth-token",
            "~/.config/hp-llm",
            "~/.ssh",
        ]
    )
    """The operator's files and directories (globs allowed) the doctor checks the ``agy``
    user cannot read: the credentials a worker's prompt could be asked to send to Google."""
    operator_repos: list[str] = Field(default_factory=list)
    """The operator's repositories. The doctor searches each, as the ``agy`` user, for
    anything that user can write: the ``.git``, its ``hooks`` and ``config`` are how a
    worker could run code as the operator. Name every repository the operator works in;
    empty is a FAIL of the doctor's ``agy_isolation`` check, since it would check none."""

    @field_validator("unreadable_paths", "operator_repos", "read_roots", "write_roots")
    @classmethod
    def _entries_can_be_expanded(cls, value: list[str], info: Any) -> list[str]:
        """An entry whose ``~user`` names no user, or that holds a NUL, names no path: it is
        refused when the settings load, since a check that skipped it would pass having
        looked at nothing."""
        for entry in value:
            try:
                expand_task_path(entry, f"[backends.agy].{info.field_name}")
            except ValueError as exc:
                raise ValueError(f"{info.field_name}: {exc}") from exc
        return value

    skills: list[str] = Field(default_factory=lambda: list(DEFAULT_SKILLS))
    """The skills copied, read-only, into the per-account root ``agy`` loads: each the name
    of one directory of :attr:`skills_source`."""

    @field_validator("write_roots")
    @classmethod
    def _write_roots_are_absolute(cls, value: list[str]) -> list[str]:
        """The runner hands each to ``find`` after each run: a relative one would be read
        against whatever directory that runs in, and one starting with ``-`` as an option."""
        for entry in value:
            if not expand_task_path(entry, "[backends.agy].write_roots").is_absolute():
                raise ValueError(f"write_roots: {entry!r} is not an absolute path")
        return value

    @field_validator("skills")
    @classmethod
    def _skills_are_single_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not SKILL_NAME.fullmatch(name) or ".." in name:
                raise ValueError(
                    f"skills: {name!r} is not the name of one skill directory (letters, digits, "
                    "'.', '_' and '-', no '/' and no '..')"
                )
        return value

    skills_source: str = "~/.claude/skills"
    """Where those skills are read from."""
    allow_commands: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOW_COMMANDS))
    """Commands the worker may run without a prompt (``permissions.allow``
    ``command(<name>)`` rules)."""
    guard_allowed_tools: list[str] = Field(
        default_factory=lambda: list(DEFAULT_GUARD_ALLOWED_TOOLS)
    )
    """Tool names the guard lets through; all others are denied."""
    claude_tools: dict[str, list[str]] = Field(default_factory=dict)
    """``[backends.agy.claude_tools]``: rows that add to or replace
    :data:`DEFAULT_CLAUDE_TOOLS`, each a Claude Code tool name a task's
    ``allowed_tools`` may list and the ``agy`` tools it grants. An empty list is the
    operator's statement that the tool is not available on ``agy``; a task that lists
    a name with no row is refused."""

    @model_validator(mode="after")
    def _claude_tools_are_guard_tools(self) -> AgySettings:
        """An operator's row that grants a tool the guard denies would grant nothing:
        refused when the settings load. The default rows are not held to it, so a guard
        narrowed by ``guard_allowed_tools`` still loads; the guard denies what it denies
        whatever a row says."""
        allowed = set(self.guard_allowed_tools)
        for name, tools in self.claude_tools.items():
            denied = sorted(set(tools) - allowed)
            if denied:
                raise ValueError(
                    f"claude_tools.{name}: {', '.join(denied)} not in guard_allowed_tools, "
                    "so the guard would deny what the row grants"
                )
        return self

    models: dict[str, AgyModelRow] = Field(default_factory=dict)
    """``[backends.agy.models.<name>]``: rows that add to or replace
    :data:`DEFAULT_MODELS`."""

    def resolved_executable(self) -> str:
        """:attr:`executable` as an absolute path when it is on the supervisor's ``PATH``.

        The ``agy`` binary is always run through ``sudo``, which finds a bare name on its
        own ``secure_path`` (``/usr/local/bin`` is not on it everywhere) and not on the
        supervisor's. The doctor, the usage poll and the dispatch all use this one string,
        so what the doctor finds is what runs. A name that is not found is returned as it is
        and refused by the caller's own check.
        """
        return shutil.which(self.executable) or self.executable

    def claude_tool_table(self) -> dict[str, tuple[str, ...]]:
        """Each Claude Code tool name a task may list, and the ``agy`` tools it grants:
        the defaults, then this table's rows."""
        return {
            **DEFAULT_CLAUDE_TOOLS,
            **{name: tuple(tools) for name, tools in self.claude_tools.items()},
        }

    def task_permission_rules(self, allowed_tools: Iterable[str]) -> list[str]:
        """The ``permissions.allow`` rules a task's ``allowed_tools`` add to the worker's,
        in order and once each. A name with no row raises :class:`UnmappedClaudeTools`;
        the dispatch refuses such a task first (:meth:`unmapped_tools`)."""
        unmapped = self.unmapped_tools(allowed_tools)
        if unmapped:
            raise UnmappedClaudeTools(unmapped)
        table = self.claude_tool_table()
        rules: dict[str, None] = {}
        for name in allowed_tools:
            for tool in table[name]:
                for rule in TOOL_PERMISSION_RULES.get(tool, ()):
                    rules[rule] = None
        return list(rules)

    def permission_allow(self, allowed_tools: Iterable[str]) -> list[str]:
        """The worker's whole ``permissions.allow`` list for a task: ``command(<c>)`` for
        each of :attr:`allow_commands`, then the rules the task's ``allowed_tools`` add
        (:meth:`task_permission_rules`), in order and once each. A task's grants only add
        to the worker's own."""
        allow = dict.fromkeys(f"command({c})" for c in self.allow_commands)
        allow.update(dict.fromkeys(self.task_permission_rules(allowed_tools)))
        return list(allow)

    def unmapped_tools(self, allowed_tools: Iterable[str]) -> list[str]:
        """The names in ``allowed_tools`` that :meth:`claude_tool_table` has no row for."""
        table = self.claude_tool_table()
        return [name for name in dict.fromkeys(allowed_tools) if name not in table]

    def guard_denied_tools(self, allowed_tools: Iterable[str]) -> list[str]:
        """The names in ``allowed_tools`` whose row grants ``agy`` tools of which the guard
        lets none through (:attr:`guard_allowed_tools`): a worker granted one would be
        denied every call it makes with it. An empty row grants nothing and is not one;
        a name with no row is :meth:`unmapped_tools`' and not one either."""
        table = self.claude_tool_table()
        allowed = set(self.guard_allowed_tools)
        return [
            name
            for name in dict.fromkeys(allowed_tools)
            if table.get(name) and not allowed.intersection(table[name])
        ]

    def model_table(self) -> dict[str, AgyModelRow]:
        """The models a task may name: the defaults, then this table's rows."""
        return {**DEFAULT_MODELS, **self.models}


def workspace_for(template: str, task_id: str) -> Path | None:
    """``[backends.agy].workspace_template`` ``template`` for the task ``task_id``, with
    a leading ``~`` expanded; ``None`` for an empty template. Raises
    :class:`~claude_task_runner.config.paths.TaskTemplateError` or
    :class:`~claude_task_runner.config.paths.TaskPathError` (both ``ValueError``)."""
    rendered = render_task_template(template, task_id, "[backends.agy].workspace_template")
    if rendered is None:
        return None
    return expand_task_path(rendered, "[backends.agy].workspace_template")


def agy_settings(table: Any) -> AgySettings:
    """``[backends.agy]`` as :class:`AgySettings`.

    ``table`` is ``Settings.backends["agy"]``, ``{}`` when absent.
    """
    return AgySettings.model_validate(table or {})
