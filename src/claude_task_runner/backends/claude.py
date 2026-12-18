"""The ``claude`` backend: Anthropic's Claude Code CLI (ADR-0045).

Its argv is ``claude --print`` with the task's flags, an account's environment is
``CLAUDE_CONFIG_DIR`` and its long-lived OAuth token, and a session is a JSONL under
the account's own config directory. ``tests/unit/test_backend_claude.py`` and
``tests/unit/test_claude_spawn_oracle.py`` pin all three against literal copies of
the inline code of ``runner/dispatcher.py`` at the last commit before ADR-0045.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from claude_task_runner import path_stat
from claude_task_runner.as_user import Runner, ask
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
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.paths import (
    ConfigDirError,
    effective_config_dir,
    existing_config_dir,
)
from claude_task_runner.runner.effort_levels import UnknownEffortLevel, validate_effort
from claude_task_runner.runner.session import (
    ResumeStrategy,
    SessionLookupError,
    is_session_id,
)
from claude_task_runner.runner.stream import StreamSummary, parse_lines
from claude_task_runner.usage.api_source import ApiUsageSource
from claude_task_runner.usage.source import ClaudeUsageSource

if TYPE_CHECKING:
    from pydantic import BaseModel

    from claude_task_runner.config.schema import AccountSettings, Settings
    from claude_task_runner.queue.schema import Task
    from claude_task_runner.usage.source import UsageSource

logger = logging.getLogger(__name__)

# Bash patterns that an autonomous extraction agent must be able to
# run end-to-end without an interactive operator. ``--permission-mode
# acceptEdits`` only auto-grants Write/Edit; shell commands still
# require either a per-invocation interactive grant (impossible in
# ``--print`` mode) or an explicit allow pattern at session start.
#
# Without these, the Lowe 2009 omalizumab agent (observed 2026-05-21)
# completed Phases 1-5 — read source PDFs, drafted the model + vignette,
# wrote NEWS.md, wrote the operator-handoff report — then hit "Claude
# requested permissions to run this command" prompts on the Phase 6
# steps (``Rscript -e 'nlmixr2lib::buildModelDb()'``, ``git add ...``,
# ``git commit``, ``git push``) and exited via ``end_turn`` with the
# work uncommitted and unpushed. The operator then had to rebase,
# regen registry artifacts, commit, and push by hand — wasteful and
# defeats the autonomous-dispatch design.
#
# The list is conservative: enumerated explicit prefixes only, no
# wildcards alone (would gate the whole tool). Add patterns here if
# a queue regularly needs another command; this list is what every
# dispatched agent sees by default.
_DEFAULT_BASH_ALLOW_PATTERNS: tuple[str, ...] = (
    # Version control. Read-only (status, log, diff, branch) and
    # write (add, commit, push, fetch, rebase, restore) are all here.
    "Bash(git *)",
    # R script invocations: package building (``Rscript -e
    # 'devtools::load_all(); buildModelDb()'``), vignette render
    # (``Rscript -e 'rmarkdown::render(...)'``), convention check
    # (``Rscript -e 'nlmixr2lib::checkModelConventions(...)'``), and
    # the full check pipeline (``Rscript -e 'devtools::check()'``).
    "Bash(Rscript *)",
    "Bash(R *)",
    # Build orchestration (``make check`` etc.).
    "Bash(make *)",
)


def _bash_allow_settings_json() -> str:
    """Build the ``--settings`` JSON string used to widen permissions.

    Returns a JSON document (as a string) with a single
    ``permissions.allow`` list. Claude Code merges this with any
    project-local ``settings.local.json``, so per-repo allow lists
    remain in effect — these are the strictly additional patterns
    the runner injects on every dispatch.
    """
    payload = {"permissions": {"allow": list(_DEFAULT_BASH_ALLOW_PATTERNS)}}
    return json.dumps(payload, separators=(",", ":"))


_FIND_SESSION = (
    'if test -d "$1"; then '
    'if find "$1" -mindepth 2 -maxdepth 2 -name "$2.jsonl" -print -quit | grep -q .; '
    "then echo yes; else echo no; fi; else echo no; fi"
)
"""What the account's user runs: ``yes`` when ``<projects>/<slug>/<id>.jsonl`` is there."""


def session_jsonl_exists(
    session_id: str,
    *,
    claude_projects_dir: Path,
    linux_user: str | None = None,
    run: Runner | None = None,
) -> bool:
    """True iff a JSONL for ``session_id`` is found under ``claude_projects_dir``.

    Scans recursively because Claude Code namespaces sessions by
    project directory; the project dir name is a slug we can't recover
    from the session id alone. The directory is the ``projects`` folder of
    the account the session lives in (:func:`config.paths.claude_projects_dir`):
    each account keeps its sessions under its own ``CLAUDE_CONFIG_DIR``, so
    ``claude --resume`` finds a session only when run with that account's.

    An account that runs as another user keeps it in that user's home, which the
    supervisor may not be able to enter: the user is asked (``find`` as that user,
    :func:`as_user.ask`). An id that is not a plain id (:func:`runner.session.is_session_id`)
    is no session. A place that cannot be searched, or a user who cannot be asked, is a
    :class:`SessionLookupError`, never "no".
    """
    if not is_session_id(session_id):
        return False
    base = claude_projects_dir
    if needs_sudo(linux_user):
        found = ask(str(linux_user), _FIND_SESSION, str(base), session_id, run=run)
        if found is None:
            raise SessionLookupError(
                f"could not ask {linux_user!r} whether session {session_id} is under {base} "
                "(sudo -n -u must be allowed to run sh as that user)"
            )
        return found
    target = f"{session_id}.jsonl"
    try:
        if not path_stat.exists(base):
            return False
        for project_dir in base.iterdir():
            if path_stat.is_dir(project_dir) and path_stat.exists(project_dir / target):
                return True
    except OSError as exc:
        raise SessionLookupError(f"cannot search {base} for session {session_id}: {exc}") from exc
    return False


class ClaudeBackend:
    """Claude Code (``claude``), the default backend."""

    api_version: ClassVar[int] = API_VERSION
    name: ClassVar[str] = "claude"
    data_egress: ClassVar[str] = "anthropic"
    requires_linux_user: ClassVar[bool] = False
    settings_model: ClassVar[type[BaseModel] | None] = None

    def default_executable(self, settings: Settings) -> str:
        """``[claude].executable``."""
        return settings.claude.executable

    def account_env(self, config_dir: str) -> dict[str, str]:
        """``CLAUDE_CONFIG_DIR`` for a non-default account, and its long-lived
        OAuth token when it has one.

        When ``config_dir`` is set (a non-default Claude account, e.g.
        ``~/.claude_personal``) the spawned ``claude --print`` must read the
        credentials the supervisor's ``/usage`` capture uses; without it every
        dispatched task would hit the default ``~/.claude`` account, which may be
        at a different or depleted quota. When the account is on a long-lived
        OAuth token (``<config_dir>/oauth-token``, from ``claude setup-token``)
        ``CLAUDE_CODE_OAUTH_TOKEN`` is exported as well, so the CLI bypasses
        ``.credentials.json``, with the same file lookup the usage source uses so
        both agree on which token an account is on.

        Raises :class:`BackendUnavailable` when ``config_dir`` cannot be expanded
        or does not exist.
        """
        if not config_dir:
            return {}
        try:
            config_path = existing_config_dir(config_dir)
        except ConfigDirError as exc:
            raise BackendUnavailable(str(exc)) from exc
        env = {"CLAUDE_CONFIG_DIR": str(config_path)}
        # Local import — keeps `oauth_token_file` out of the dispatcher's
        # cold-start path for single-account deployments.
        from claude_task_runner.usage.oauth_token_file import read_long_lived_token

        long_lived = read_long_lived_token(config_dir)
        if long_lived is not None:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = long_lived
        return env

    def build_argv(self, request: SpawnRequest) -> list[str]:
        """Build the argv for ``subprocess.Popen``.

        Always emits ``--print --output-format=stream-json --verbose`` (the
        combination that produces the NDJSON we parse). The ``--verbose``
        flag is required by the claude CLI when ``--print`` is paired with
        stream-json output.

        Always emits ``--effort <request.effort>`` too. ``claude`` does not fail
        on an effort it does not know; it warns on stderr and uses its default,
        so the level must be one the CLI accepts. ``[effort_levels]`` is what
        guarantees that: the supervisor parks a task whose (model, effort) it
        rejects, and the doctor's ``effort_levels_cli`` check tries every
        configured level against the installed CLI.

        ``add_dirs`` (when non-empty) widens the spawned agent's sandbox
        beyond its cwd; each path is forwarded as ``--add-dir <path>``.
        The caller resolves the list via :mod:`runner.add_dirs` so that
        the queue dir is always present and per-task entries are
        validated.

        A ``--settings`` JSON is always emitted to grant the
        ``Bash(git *)``, ``Bash(Rscript *)``, ``Bash(R *)``, and
        ``Bash(make *)`` permissions — without these the autonomous
        agent can read sources and write files but cannot run the Phase 4
        convention check, the Phase 5 vignette render, or the Phase 6
        git commit + push, so it exits via ``end_turn`` with the work
        on disk but uncommitted. See ``_DEFAULT_BASH_ALLOW_PATTERNS``
        for the full list and rationale.
        """
        task, plan = request.task, request.plan
        argv: list[str] = [
            request.executable,
            "--print",
            "--output-format=stream-json",
            "--verbose",
            # Autonomous dispatch can't honour interactive permission grants;
            # the default permission policy in ``--print`` mode blocks every
            # first-time Write/Edit/Bash-redirect with "Claude requested
            # permissions to write to <path>, but you haven't granted it yet".
            # ``acceptEdits`` auto-grants file edits (Write/Edit and bash
            # redirects within the allowed-dir scope) while still gating
            # destructive shell operations and out-of-scope paths. Without
            # this flag the agent reads sources, drafts the model in
            # conversation, and exits cleanly via ``end_turn_no_output``
            # because every Write attempt was blocked (observed 2026-05-21
            # with task ``130-lowe_2009_omalizumab``).
            "--permission-mode",
            "acceptEdits",
            # See ``_DEFAULT_BASH_ALLOW_PATTERNS`` for why this is always set.
            "--settings",
            _bash_allow_settings_json(),
        ]
        if request.model:
            argv.extend(["--model", request.model])
        # The effort :meth:`resolve_model` served, which for claude is the task's, checked
        # against [effort_levels] (ADR-0010). Always passed, resumes included: without it
        # claude runs at its per-model default (medium for claude-opus-5-5 in
        # Claude Code 2.1.281), whatever the task asks for.
        argv.extend(["--effort", request.effort])
        if task.allowed_tools:
            argv.extend(["--allowedTools", ",".join(task.allowed_tools)])
        for extra_dir in request.add_dirs:
            argv.extend(["--add-dir", str(extra_dir)])
        if plan.strategy is ResumeStrategy.RESUME and plan.session_id:
            argv.extend(["--resume", plan.session_id])
        argv.extend(plan.extra_args)
        # The "--" separator is required: Claude's CLI parses --allowedTools as
        # variadic (<tools...>), so without an explicit terminator it greedily
        # consumes the trailing positional prompt as another tool name and the
        # subprocess errors out with "Input must be provided either through stdin
        # or as a prompt argument when using --print".
        argv.append("--")
        argv.append(plan.prompt)
        return argv

    def parse_lines(
        self, lines: Iterable[str | bytes], *, summary: StreamSummary | None = None
    ) -> Iterator[Any]:
        """``claude --output-format=stream-json`` lines, as :func:`runner.stream.parse_lines`."""
        return parse_lines(lines, summary=summary)

    def usage_source(
        self, settings: Settings, queue_path: Path, account: AccountSettings
    ) -> UsageSource:
        """The account's source for ``[usage].source``: the ``/usage`` panel read
        through a TTY, the rate-limit headers of a probe request, or the API with
        the TTY as its fall-back.

        Pinned to the account's ``config_dir``: the only account's source for a
        one-account queue, one per account inside the multi-account wrapper
        otherwise.

        When ``<config_dir>/oauth-token`` exists the account is on a
        ``claude setup-token`` long-lived bearer. The TTY fall-through in
        ``api_then_tty`` cannot recover a revoked long-lived token (the CLI uses
        the same bearer and will also 401), so the composite is dropped and the
        API source is used alone. A 401 then surfaces as
        :class:`UsageApiAuthExpired` → ``ERROR_DRIFT`` rather than being swallowed
        by a TTY timeout the supervisor can't act on.
        """
        from claude_task_runner.usage.oauth_token_file import oauth_token_path
        from claude_task_runner.usage.source import ApiThenTtyUsageSource

        config_dir = account.config_dir
        linux_user = account.linux_user
        mode = settings.usage.source
        try:
            long_lived = path_stat.exists(oauth_token_path(config_dir, linux_user))
        except (ConfigDirError, OSError) as exc:
            # The user behind a ~user config_dir was removed after the settings
            # loaded, or the file cannot be checked: build the composite source,
            # whose captures then fail for this account alone, loudly.
            logger.warning("cannot check %s for a long-lived token: %s", config_dir, exc)
            long_lived = False

        if mode == "tty":
            # The TTY capture reads the account's claude.ai login whether or not
            # a long-lived token exists; without that login it fails with
            # UsageCaptureLoginRequired (ADR-0039). No composite to undo.
            return self._tty_source(settings, queue_path, config_dir, linux_user)
        if mode == "api":
            return self._api_source(settings, config_dir, linux_user)
        if mode == "api_then_tty":
            if long_lived:
                return self._api_source(settings, config_dir, linux_user)
            return ApiThenTtyUsageSource(
                api=self._api_source(settings, config_dir, linux_user),
                tty=self._tty_source(settings, queue_path, config_dir, linux_user),
            )
        raise ValueError(f"unknown [usage].source: {mode!r}")

    @staticmethod
    def _tty_source(
        settings: Settings, queue_path: Path, config_dir: str, linux_user: str | None
    ) -> ClaudeUsageSource:
        """The TTY capture source; never for an account run as another Linux user, which
        the capture would read as the supervisor (the source refuses it, as the settings do)."""
        return ClaudeUsageSource(
            settings.usage,
            RealClock(),
            captures_dir=queue_path / ".claude_task_runner" / "usage_captures",
            claude_executable=settings.claude.executable,
            claude_config_dir=config_dir,
            linux_user=linux_user,
        )

    @staticmethod
    def _api_source(settings: Settings, config_dir: str, linux_user: str | None) -> ApiUsageSource:
        return ApiUsageSource(
            RealClock(),
            config_dir=config_dir,
            linux_user=linux_user,
            probe_model=settings.usage.api_probe_model,
            timeout_s=settings.usage.api_timeout_s,
        )

    def policy_dir(self, account: AccountSettings, settings: Settings) -> str:
        """The account's own ``config_dir`` (empty: the defaults apply)."""
        return account.config_dir

    def session_exists(self, session_id: str, config_dir: str, linux_user: str | None) -> bool:
        """Whether ``<account dir>/projects/<slug>/<session_id>.jsonl`` exists.

        The account dir is :func:`config.paths.effective_config_dir`: an empty
        ``config_dir`` is the default ``~/.claude`` of the user the worker runs
        as. One that cannot be expanded holds no session; the dispatch then
        refuses the same directory with its own reason.
        """
        try:
            projects = effective_config_dir(config_dir, linux_user) / "projects"
        except ConfigDirError as exc:
            logger.debug("no session %s: the account's config_dir is unusable: %s", session_id, exc)
            return False
        return session_jsonl_exists(session_id, claude_projects_dir=projects, linux_user=linux_user)

    def prepare(self, request: SpawnRequest) -> None:
        """Pre-trust the task's working dir and mark onboarding complete in the
        account's ``.claude.json`` (ADR-0019). Idempotent: it writes only when a
        flag changes.

        ``--print`` mode doesn't paint the TUI trust prompt, but the trust state
        is still consulted; without this entry a fresh ``config_dir`` can bounce
        the dispatch on first use. Raises ``TaskPathError`` when the working dir
        cannot be expanded, and :class:`BackendUnavailable` when another user's file cannot
        be prepared as that user (:func:`claude_init.ensure_initialized`).
        """
        from claude_task_runner.claude_init import ClaudeInitError, ensure_initialized

        task = request.task
        trust_dir = task.working_dir if task.working_dir else Path.cwd()
        try:
            ensure_initialized(request.config_dir or None, trust_dir, request.linux_user)
        except ClaudeInitError as exc:
            raise BackendUnavailable(str(exc)) from exc

    def resolve_model(
        self, model: str, effort: str, settings: Settings
    ) -> ModelResolution | Refusal:
        """``[effort_levels]``: the pair is served as written, or refused."""
        try:
            validate_effort(model, effort, settings.effort_levels)
        except UnknownEffortLevel as exc:
            code = (
                RefusalCode.MODEL_UNSUPPORTED
                if exc.accepted is None
                else RefusalCode.EFFORT_UNSUPPORTED
            )
            return Refusal(code, str(exc))
        return ModelResolution(model=model, effort=effort)

    def check_task(self, task: Task, settings: Settings) -> Refusal | None:
        """``claude`` takes every field a task has."""
        return None

    def after_run(
        self, config_dir: str, account: str | None, settings: Settings | None
    ) -> str | None:
        """Nothing of ``claude``'s guard is the runner's to check: its hook is in the
        operator's own ``settings.json``."""
        return None

    def repair_after_run(
        self,
        task_id: str,
        queue_dir: Path,
        linux_user: str | None,
        settings: Settings | None,
        started_at: datetime | None,
    ) -> list[str]:
        """Nothing: a ``claude`` worker's files are made with the operator's own umask."""
        return []

    def pools(self, table: Mapping[str, Any]) -> list[str]:
        """``claude`` has one quota per account."""
        return []

    def workspace(self, task: Task, settings: Settings) -> Path | None:
        """``claude`` runs in the task's own ``working_dir``."""
        return None

    def capabilities(self, config_dir: str, settings: Settings) -> Capabilities:
        """Everything: the skills load from the account's own ``<config_dir>/skills``
        (``install-skills`` puts them there, the doctor checks) and the operator's
        ``git-guard.sh`` rides in Claude Code's own ``settings.json``."""
        return Capabilities(provided=frozenset(Capability))

    def doctor_checks(self, settings: Settings, queue_dir: Path) -> list[Callable[[], Any]]:
        """The ``claude`` binary and the effort levels it accepts."""
        from claude_task_runner.doctor import checks

        return [
            lambda: checks.check_claude_binary(settings),
            lambda: checks.check_effort_levels_cli(settings),
        ]


if TYPE_CHECKING:
    _satisfies_the_interface: Backend = ClaudeBackend()

__all__ = ["ClaudeBackend"]
