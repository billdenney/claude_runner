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

An ``agy`` worker runs as its own Linux user (:attr:`AgyBackend.requires_linux_user`):
its hook root and the state directory are the operator's, readable and not writable by
that user, it works in a clone it owns, and the supervisor's environment does not reach
it (ADR-0045 section 8). Without that the guard would be a request, not a barrier.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from claude_task_runner import path_stat
from claude_task_runner.as_user import can
from claude_task_runner.backends.agy.guard import self_test
from claude_task_runner.backends.agy.modes import repair_modes
from claude_task_runner.backends.agy.root import (
    RootError,
    _skill_files,
    account_dir,
    ensure_root,
    git_guard_script,
    githooks_dir,
    plan_root,
    state_root,
    verify_account,
)
from claude_task_runner.backends.agy.settings import (
    AgyModelRow,
    AgySettings,
    agy_settings,
    workspace_for,
)
from claude_task_runner.backends.agy.stream import parse_lines as parse_agy_lines
from claude_task_runner.backends.agy.usage import AgyUsageSource
from claude_task_runner.backends.agy.workspace import workspace_problem
from claude_task_runner.backends.base import (
    API_VERSION,
    Backend,
    BackendUnavailable,
    Capabilities,
    ConfiguresWorkerGit,
    ModelResolution,
    Refusal,
    RefusalCode,
    SpawnRequest,
)
from claude_task_runner.capabilities import Capability
from claude_task_runner.clock import RealClock
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.loader import PER_ACCOUNT_TOML_NAME
from claude_task_runner.config.paths import (
    ConfigDirError,
    TaskPathError,
    expand_config_dir,
    expand_task_path,
)
from claude_task_runner.queue.store import runtime_path
from claude_task_runner.runner.session import ResumeStrategy
from claude_task_runner.runner.stream import StreamSummary

if TYPE_CHECKING:
    from pydantic import BaseModel

    from claude_task_runner.config.schema import AccountSettings, Settings
    from claude_task_runner.queue.schema import Task
    from claude_task_runner.usage.source import UsageSource


logger = logging.getLogger(__name__)

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
"""What a conversation id looks like; anything else is not looked up as a file name."""


class AgyBackend:
    """The Google Antigravity CLI (``agy``)."""

    api_version: ClassVar[int] = API_VERSION
    name: ClassVar[str] = "agy"
    data_egress: ClassVar[str] = "google"
    settings_model: ClassVar[type[BaseModel] | None] = AgySettings
    requires_linux_user: ClassVar[bool] = True

    @staticmethod
    def _cfg(settings: Settings) -> AgySettings:
        return agy_settings(settings.backends.get("agy"))

    def default_executable(self, settings: Settings) -> str:
        """``[backends.agy].executable``, as an absolute path when it is on the ``PATH``."""
        return self._cfg(settings).resolved_executable()

    def account_env(self, config_dir: str) -> dict[str, str]:
        """The account's ``HOME``, which is its login: ``agy`` keeps its sign-in and its
        conversations under ``$HOME/.gemini``.

        This is the whole environment the worker is given. It runs through ``sudo -n -u``
        as its own user, so nothing else of the supervisor's environment (tokens, API
        keys, ``PATH``) crosses; ``config_dir`` is that user's home, and an account
        without one cannot start a worker. Because nothing else crosses, the
        ``GIT_CONFIG_COUNT`` written here cannot collide with one the supervisor has.

        This is the whole environment the worker is given, bar what
        :meth:`worker_git_env` adds. It runs through ``sudo -n -u`` as its own user, so
        nothing else of the supervisor's environment (tokens, API keys, ``PATH``)
        crosses; ``config_dir`` is that user's home, and an account without one cannot
        start a worker.
        """
        if not config_dir:
            raise BackendUnavailable(
                "an agy account's config_dir is its worker user's home; it is empty"
            )
        try:
            home = expand_config_dir(config_dir)
            exists = path_stat.is_dir(home)
        except (ConfigDirError, OSError) as exc:
            raise BackendUnavailable(f"the agy account's HOME {config_dir!r}: {exc}") from exc
        if not exists:
            raise BackendUnavailable(f"the agy account's HOME does not exist: {home}")
        return {"HOME": str(home)}

    def worker_git_env(
        self, config_dir: str, account: str | None, settings: Settings | None
    ) -> dict[str, str]:
        """``core.hooksPath``, pointed at the account's hook root, when a
        ``commit_trailer`` is configured; nothing when it is not.

        That is what makes every commit an ``agy`` worker writes carry a
        ``Co-Authored-By`` naming the model. ``core.hooksPath`` rather than a
        ``commit.template``, because ``git commit -m`` ignores the template and an agent
        always commits with ``-m``, so a template would be configured, correct and never
        applied. Setting it also means the worker's clone runs NO repository hooks of
        its own; an ``agy`` workspace is a clone the pre-dispatch hook made, so there
        are none to lose.

        Nothing else of the supervisor's environment crosses ``sudo``, so the
        ``GIT_CONFIG_COUNT`` written here cannot collide with one the supervisor has.

        The root path carries the digest of the root's content, so it is computed the
        same way :meth:`prepare` builds it. The directory need not exist yet: this runs
        before ``prepare``, which creates it before the worker starts.
        """
        if settings is None or account is None or not config_dir:
            return {}
        cfg = self._cfg(settings)
        if not cfg.commit_trailer:
            return {}
        try:
            _files, root = plan_root(cfg, account_dir(cfg, account), config_dir)
        except RootError as exc:
            raise BackendUnavailable(str(exc)) from exc
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(githooks_dir(root)),
        }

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

    def workspace(self, task: Task, settings: Settings) -> Path | None:
        """``[backends.agy].workspace_template`` for ``task``, or ``None`` when it is
        empty and the worker runs in the task's own ``working_dir``."""
        try:
            return workspace_for(self._cfg(settings).workspace_template, task.id)
        except ValueError as exc:
            raise BackendUnavailable(str(exc)) from exc

    def check_task(self, task: Task, settings: Settings) -> Refusal | None:
        """Refuse a task whose ``allowed_tools`` names a Claude Code tool the worker could not
        use: one ``[backends.agy].claude_tools`` has no row for, or one whose row grants only
        tools the guard denies (``guard_allowed_tools``). Either is refused rather than
        ignored."""
        cfg = self._cfg(settings)
        unmapped = cfg.unmapped_tools(task.allowed_tools)
        if unmapped:
            return Refusal(
                RefusalCode.UNSUPPORTED_TASK_FIELD,
                f"task {task.id} sets allowed_tools {', '.join(unmapped)}, which "
                "[backends.agy].claude_tools does not map to agy tools; it is refused "
                "rather than ignored",
            )
        denied = cfg.guard_denied_tools(task.allowed_tools)
        if denied:
            return Refusal(
                RefusalCode.UNSUPPORTED_TASK_FIELD,
                f"task {task.id} sets allowed_tools {', '.join(denied)}, which "
                "[backends.agy].claude_tools maps only to agy tools that "
                "[backends.agy].guard_allowed_tools does not let through; it is refused "
                "rather than ignored",
            )
        return None

    def capabilities(self, config_dir: str, settings: Settings) -> Capabilities:
        """``skills`` when the root can be built from the operator's skills, and
        ``git_guard`` when the operator's guard is set, is a file and passes its
        self-test. With no guard configured ``agy`` refuses every task that needs it."""
        cfg = self._cfg(settings)
        provided: set[Capability] = set()
        refusals: dict[Capability, str] = {}
        try:
            script = git_guard_script(cfg)
        except RootError as exc:
            refusals[Capability.GIT_GUARD] = str(exc)
        else:
            problem = self_test(str(script), bash=cfg.guard_bash, python=cfg.guard_python)
            if problem is None:
                provided.add(Capability.GIT_GUARD)
            else:
                refusals[Capability.GIT_GUARD] = problem
        try:
            _skill_files(cfg)
            provided.add(Capability.SKILLS)
        except RootError as exc:
            refusals[Capability.SKILLS] = str(exc)
        return Capabilities(provided=frozenset(provided), refusals=refusals)

    def prepare(self, request: SpawnRequest) -> None:
        """Check the task's workspace, then build (or find) the account's hook root,
        before the argv that names it.

        The workspace must be a clone the worker's user owns: a linked worktree has no
        repository of its own, so write access to it is write access to the operator's.
        """
        if request.settings is None:
            raise BackendUnavailable("the agy backend needs the settings to start a worker")
        problem = self._workspace_problem(request)
        if problem is not None:
            raise BackendUnavailable(problem)
        self._root(request)

    def _workspace_problem(self, request: SpawnRequest) -> str | None:
        task = request.task
        if task.working_dir is None:
            return f"task {task.id} has no working_dir; an agy task works in a clone its user owns"
        if request.settings is None:
            return "the agy backend needs the settings to start a worker"
        try:
            workspace = expand_task_path(task.working_dir, "working_dir")
            homes = [str(expand_config_dir(request.config_dir))] if request.config_dir else []
            state_dir = str(state_root(self._cfg(request.settings)))
        except (TaskPathError, ConfigDirError, RootError) as exc:
            return str(exc)
        return workspace_problem(workspace, request.linux_user, homes=homes, state_dir=state_dir)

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
        are those :meth:`resolve_model` gave the dispatch (the bare model id, effort as
        ``--effort``), which arrive in the request,
        the shell commands the worker may run are ``permissions.allow`` rules (``allow_commands``,
        plus what the task's ``allowed_tools`` grant through ``claude_tools``), and the
        account's hook root is added with ``--add-dir`` after the task's own directories.
        """
        settings = request.settings
        if settings is None:
            raise BackendUnavailable("the agy backend needs the settings to start a worker")
        task, plan = request.task, request.plan
        unsupported = self.check_task(task, settings)
        if unsupported is not None:
            raise BackendUnavailable(str(unsupported))
        cfg = self._cfg(settings)
        rules = {"permissions": {"allow": cfg.permission_allow(task.allowed_tools)}}
        argv = [
            request.executable,
            f"--print={plan.prompt}",
            "--output-format=stream-json",
            "--model",
            request.model,
            "--effort",
            request.effort,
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
        """Whether the hook roots of the account are still as they were built (ADR-0045 §8).

        Every root the account has is checked, so a run that started under a root a
        setting has since superseded is checked against that one, not against what the
        settings say now. A worker that changed one ran its later tool calls under
        a different guard, so the run is not trusted.
        """
        if settings is None:
            return "the hook root cannot be checked: the settings are not available"
        cfg = self._cfg(settings)
        try:
            accounts = account_dir(cfg, account or "default")
        except RootError as exc:
            return f"the hook root cannot be checked: {exc}"
        return verify_account(accounts)

    def repair_after_run(
        self,
        task_id: str,
        queue_dir: Path,
        linux_user: str | None,
        settings: Settings | None,
        started_at: datetime | None,
    ) -> list[str]:
        """Group read and write, as the worker's user, for the files and directories it owns
        under each ``[backends.agy].write_roots`` directory and the task's sidecar directory
        (:mod:`agy.modes`): a file made ``0644`` (``agy``'s file tool) or ``0600`` (one
        renamed into place from a temporary file) has its ACL mask capped at read or at
        nothing. Only what changed status since about ``started_at`` is touched, and
        all the roots share one time limit. A run without a separate user, or without the
        settings, has nothing to repair."""
        if settings is None or not linux_user or not needs_sudo(linux_user):
            return []
        cfg = self._cfg(settings)
        roots: list[str] = []
        failures: list[str] = []
        for entry in cfg.write_roots:
            try:
                roots.append(str(expand_task_path(entry, "[backends.agy].write_roots")))
            except ValueError as exc:
                failures.append(str(exc))
        try:
            sidecar = runtime_path(queue_dir) / "sidecar" / task_id
        except OSError:
            sidecar = None
        if sidecar is not None and sidecar.is_dir():
            roots.append(str(sidecar))
        return failures + repair_modes(linux_user, roots, started_at=started_at)

    def parse_lines(
        self, lines: Iterable[str | bytes], *, summary: StreamSummary | None = None
    ) -> Iterator[Any]:
        """``agy --output-format=stream-json`` lines, as :func:`agy.stream.parse_lines`."""
        return parse_agy_lines(lines, summary=summary)

    def policy_dir(self, account: AccountSettings, settings: Settings) -> str:
        """Where this account's ``runner-account.toml`` lives: the operator's, not the
        worker's home.

        An ``agy`` account's ``config_dir`` is its worker's home, which the supervisor may
        not be able to enter and which the worker could write, so the policy that throttles
        it is not kept there. Resolution order under ``<state_dir>``:

        1. ``<state_dir>/<account name>`` (for example ``.../agy.gemini``) when that
           directory exists and holds ``runner-account.toml``. Testing for the file, not
           just the directory, matters because each pool account's directory already exists
           to hold its hook roots, so returning one without ``runner-account.toml`` would
           silently drop a policy written in the block directory.
        2. ``<state_dir>/<block name>`` (the account name with its ``.<pool>`` suffix
           removed) when that directory exists, shared across the block's pool accounts.
        3. ``""`` (the defaults) otherwise, or when ``state_dir`` is unusable: nothing has
           to be created for an account that wants the defaults.
        """
        block = account.name.removesuffix(f".{account.pool}") if account.pool else account.name
        try:
            root = state_root(self._cfg(settings))
            if account.pool and block != account.name:
                own = root / account.name
                if path_stat.is_dir(own) and path_stat.is_file(own / PER_ACCOUNT_TOML_NAME):
                    return str(own)
            directory = root / block
            return str(directory) if path_stat.is_dir(directory) else ""
        except (RootError, OSError):
            return ""  # an unusable state_dir is reported by the doctor and by the root build

    def session_exists(self, session_id: str, config_dir: str, linux_user: str | None) -> bool:
        """Whether ``<HOME>/.gemini/antigravity-cli/conversations/<id>.db`` exists.

        The home is another user's, which the supervisor cannot enter, so a worker's user
        answers: ``sudo -n -u <user> test -f <path>``. An id that is not a plain id, or
        any failure to ask, is no session.
        """
        if not config_dir or not _SESSION_ID.fullmatch(session_id):
            return False
        try:
            home = expand_config_dir(config_dir)
        except ConfigDirError:
            return False
        target = home / ".gemini" / "antigravity-cli" / "conversations" / f"{session_id}.db"
        if not needs_sudo(linux_user):
            try:
                return target.is_file()
            except OSError:
                return False
        found = can(str(linux_user), "-f", str(target))
        if found is None:
            logger.debug("no session %s: %s's user could not be asked", session_id, linux_user)
        return found is True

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
            executable=self._cfg(settings).resolved_executable(),
            pool=account.pool,
            home=account.config_dir,
            linux_user=account.linux_user,
        )

    def doctor_checks(self, settings: Settings, queue_dir: Path) -> list[Callable[[], Any]]:
        """The ``agy`` binary, the model rows against ``agy models``, the guard, the
        worker's isolation, and what the supervisor and the worker share in the queue."""
        from claude_task_runner.backends.agy.doctor import agy_checks

        return agy_checks(settings, queue_dir)


if TYPE_CHECKING:
    _satisfies_the_interface: Backend = AgyBackend()
    _configures_worker_git: ConfiguresWorkerGit = AgyBackend()

__all__ = ["AgyBackend"]
