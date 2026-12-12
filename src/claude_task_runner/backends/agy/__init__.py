"""The ``agy`` backend: the Google Antigravity CLI (ADR-0045).

``agy`` serves Gemini models and, through the same login, Claude models. Its
quota is two pools per account (one weekly and one five-hour limit each), which the
supervisor sees as one account per pool (:attr:`AccountSettings.pool`). It sends
the prompt and the files its tools read to Google, so it is off until
``[backends.agy].enabled`` is set.

What ``agy`` does that this backend relies on was checked against ``agy`` 1.5.29
with trivial prompts in empty directories (``tests/fixtures/agy``), and the claims
that need the real binary are in ``tests/live``:

* ``--model <bare id> --effort <level>``; ``agy`` itself refuses an effort a model
  lacks, so a task is never run at another effort (a mapping is the operator's);
* ``--resume <conversation id>`` works from another directory and with another model;
* a different ``HOME`` is a different login, which is how an account is isolated;
* ``--settings`` carries ``permissions.allow`` rules but no hooks, and a hook is
  read from ``<dir>/.agents/hooks.json`` of every ``--add-dir``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from claude_task_runner.backends.agy.guard import self_test
from claude_task_runner.backends.agy.root import (
    RootError,
    account_dir,
    ensure_root,
    plan_root,
    verify_root,
)
from claude_task_runner.backends.agy.settings import AgyModelRow, AgySettings, agy_settings
from claude_task_runner.backends.agy.stream import parse_lines as parse_agy_lines
from claude_task_runner.backends.agy.usage import AgyUsageSource
from claude_task_runner.backends.base import (
    API_VERSION,
    Backend,
    BackendUnavailable,
    Capabilities,
    ModelResolution,
    Refusal,
    RefusalCode,
    SpawnRequest,
)
from claude_task_runner.capabilities import Capability
from claude_task_runner.clock import RealClock
from claude_task_runner.config.paths import ConfigDirError, expand_config_dir
from claude_task_runner.runner.session import ResumeStrategy
from claude_task_runner.runner.stream import StreamSummary

if TYPE_CHECKING:
    from pydantic import BaseModel

    from claude_task_runner.config.schema import AccountSettings, Settings
    from claude_task_runner.queue.schema import Task
    from claude_task_runner.usage.source import UsageSource


class AgyBackend:
    """The Google Antigravity CLI (``agy``)."""

    api_version: ClassVar[int] = API_VERSION
    name: ClassVar[str] = "agy"
    data_egress: ClassVar[str] = "google"
    settings_model: ClassVar[type[BaseModel] | None] = AgySettings

    @staticmethod
    def _cfg(settings: Settings) -> AgySettings:
        return agy_settings(settings.backends.get("agy"))

    def default_executable(self, settings: Settings) -> str:
        """``[backends.agy].executable``."""
        return self._cfg(settings).executable

    def account_env(self, config_dir: str) -> dict[str, str]:
        """The account's ``HOME``, which is its login: ``agy`` keeps its sign-in and its
        conversations under ``$HOME/.gemini``. Empty ``config_dir`` is the supervisor's own."""
        if not config_dir:
            return {}
        try:
            home = expand_config_dir(config_dir)
        except ConfigDirError as exc:
            raise BackendUnavailable(str(exc)) from exc
        if not home.is_dir():
            raise BackendUnavailable(f"the agy account's HOME does not exist: {home}")
        return {"HOME": str(home)}

    def resolve_model(
        self, model: str, effort: str, settings: Settings
    ) -> ModelResolution | Refusal:
        """The ``agy`` id, effort and pool for a task's pair, or why not.

        An effort the model lacks is a refusal that says what the model serves; it is
        never replaced by another unless the operator mapped it (``effort_map``).
        """
        table = self._cfg(settings).model_table()
        row: AgyModelRow | None = table.get(model)
        if row is None:
            return Refusal(
                RefusalCode.MODEL_UNSUPPORTED,
                f"agy does not serve model {model!r}; it serves: {', '.join(sorted(table))}",
            )
        if effort in row.efforts:
            applied = effort
        elif effort in row.effort_map:
            applied = row.effort_map[effort]
        else:
            return Refusal(
                RefusalCode.EFFORT_UNSUPPORTED,
                f"agy serves {model!r} at {', '.join(row.efforts)}, not {effort!r}; "
                f"[backends.agy.models.{model}.effort_map] can map {effort!r} to one of them",
            )
        return ModelResolution(model=row.agy_model, effort=applied, pool=row.pool)

    def pools(self, table: Mapping[str, Any]) -> list[str]:
        """The pools the model rows draw on, sorted: one account is made per pool."""
        return sorted({row.pool for row in agy_settings(table).model_table().values()})

    def check_task(self, task: Task) -> Refusal | None:
        """``allowed_tools`` names Claude Code tools and has no meaning for ``agy``."""
        if task.allowed_tools:
            return Refusal(
                RefusalCode.UNSUPPORTED_TASK_FIELD,
                f"task {task.id} sets allowed_tools (Claude Code tool names), which the agy "
                "backend does not honour; it is refused rather than ignored",
            )
        return None

    def capabilities(self, config_dir: str, settings: Settings) -> Capabilities:
        """``skills`` when the root can be built from the operator's skills, and
        ``git_guard`` when the operator's guard is set, is a file and passes its
        self-test. With no guard configured ``agy`` refuses every task that needs it."""
        cfg = self._cfg(settings)
        provided: set[Capability] = set()
        refusals: dict[Capability, str] = {}
        if not cfg.git_guard:
            refusals[Capability.GIT_GUARD] = "no [backends.agy].git_guard is set"
        else:
            try:
                from claude_task_runner.config.paths import expand_task_path

                guard = str(expand_task_path(cfg.git_guard, "[backends.agy].git_guard"))
            except ValueError as exc:
                refusals[Capability.GIT_GUARD] = str(exc)
            else:
                problem = self_test(guard)
                if problem is None:
                    provided.add(Capability.GIT_GUARD)
                else:
                    refusals[Capability.GIT_GUARD] = problem
        try:
            from claude_task_runner.backends.agy.root import _skill_files

            _skill_files(cfg)
            provided.add(Capability.SKILLS)
        except RootError as exc:
            refusals[Capability.SKILLS] = str(exc)
        return Capabilities(provided=frozenset(provided), refusals=refusals)

    def prepare(self, request: SpawnRequest) -> None:
        """Build (or find) the account's hook root, before the argv that names it."""
        self._root(request)

    def _root(self, request: SpawnRequest) -> Path:
        if request.settings is None:
            raise BackendUnavailable("the agy backend needs the settings to start a worker")
        try:
            return ensure_root(
                self._cfg(request.settings), request.account or "default", request.config_dir
            )
        except RootError as exc:
            raise BackendUnavailable(str(exc)) from exc

    def build_argv(self, request: SpawnRequest) -> list[str]:
        """``agy --print=<prompt> --output-format=stream-json ...``.

        ``--print=<prompt>`` takes a prompt that starts with ``--``. The model and effort
        are those :meth:`resolve_model` gives (the bare model id, effort as ``--effort``),
        the shell commands the worker may run are ``permissions.allow`` rules, and the
        account's hook root is added with ``--add-dir`` after the task's own directories.
        """
        settings = request.settings
        if settings is None:
            raise BackendUnavailable("the agy backend needs the settings to start a worker")
        task, plan = request.task, request.plan
        served = self.resolve_model(task.model, task.effort, settings)
        if isinstance(served, Refusal):
            raise BackendUnavailable(str(served))
        unsupported = self.check_task(task)
        if unsupported is not None:
            raise BackendUnavailable(str(unsupported))
        cfg = self._cfg(settings)
        rules = {"permissions": {"allow": [f"command({c})" for c in cfg.allow_commands]}}
        argv = [
            request.executable,
            f"--print={plan.prompt}",
            "--output-format=stream-json",
            "--model",
            served.model,
            "--effort",
            served.effort,
            "--mode",
            "accept-edits",
            "--settings",
            json.dumps(rules, separators=(",", ":")),
        ]
        for extra_dir in request.add_dirs:
            argv.extend(["--add-dir", str(extra_dir)])
        argv.extend(["--add-dir", str(self._root(request))])
        if plan.strategy is ResumeStrategy.RESUME and plan.session_id:
            argv.extend(["--resume", plan.session_id])
        argv.extend(plan.extra_args)
        return argv

    def after_run(
        self, config_dir: str, account: str | None, settings: Settings | None
    ) -> str | None:
        """Whether the hook root the worker ran under is still as it was built (ADR-0045 §8).

        The root is read-only and named by a digest of its content; a worker that got
        past the guard's own protection of it and changed it ran its later tool calls
        under a different guard, so the run is not trusted.
        """
        if settings is None:
            return None
        cfg = self._cfg(settings)
        try:
            _, root = plan_root(cfg, account_dir(cfg.state_dir, account or "default"), config_dir)
        except RootError as exc:
            return f"the hook root cannot be checked: {exc}"
        return verify_root(root)

    def parse_lines(
        self, lines: Iterable[str | bytes], *, summary: StreamSummary | None = None
    ) -> Iterator[Any]:
        """``agy --output-format=stream-json`` lines, as :func:`agy.stream.parse_lines`."""
        return parse_agy_lines(lines, summary=summary)

    def session_exists(self, session_id: str, config_dir: str, linux_user: str | None) -> bool:
        """Whether ``<HOME>/.gemini/antigravity-cli/conversations/<id>.db`` exists."""
        try:
            home = expand_config_dir(config_dir or "~")
        except ConfigDirError:
            return False
        return (
            home / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.db"
        ).is_file()

    def usage_source(
        self, settings: Settings, queue_path: Path, account: AccountSettings
    ) -> UsageSource:
        """The account's pool, read from ``agy usage --json``."""
        if account.pool is None:
            raise BackendUnavailable(
                f"account {account.name!r} has no quota pool; an agy account is expanded into "
                "one account per pool when the settings load"
            )
        return AgyUsageSource(
            RealClock(),
            executable=self._cfg(settings).executable,
            pool=account.pool,
            home=account.config_dir,
        )

    def doctor_checks(self, settings: Settings) -> list[Callable[[], Any]]:
        """The ``agy`` binary, the model rows against ``agy models``, and the guard."""
        from claude_task_runner.backends.agy.doctor import agy_checks

        return agy_checks(settings)


if TYPE_CHECKING:
    _satisfies_the_interface: Backend = AgyBackend()

__all__ = ["AgyBackend"]
