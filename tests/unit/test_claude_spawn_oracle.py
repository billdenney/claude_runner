"""The claude backend's account environment and preparation against literal copies.

``ClaudeBackend.account_env`` and ``prepare`` do what ``_account_spawn`` and
``_task_spawn`` did inline. The two functions below are that code, copied from the last
commit before ADR-0045, so a claude-only deployment is checked against what it ran, not
against expectations written beside the backend. (The argv has the same oracle in
``test_backend_claude.py``.)
"""

from __future__ import annotations

import itertools
import json
import os
import pwd
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from claude_task_runner.backends.base import SpawnRequest
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.claude_init import ensure_initialized
from claude_task_runner.config.paths import ConfigDirError, TaskPathError, existing_config_dir
from claude_task_runner.queue.schema import Task
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import DispatchError
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.usage.oauth_token_file import read_long_lived_token


def old_account_spawn(
    claude_config_dir: str, linux_user: str | None
) -> tuple[dict[str, str] | None, list[str]]:
    """The oracle: ``_account_spawn`` of ``runner/dispatcher.py`` before ADR-0045."""
    spawn_env: dict[str, str] | None = None
    if claude_config_dir:
        try:
            config_path = existing_config_dir(claude_config_dir)
        except ConfigDirError as exc:
            raise DispatchError(str(exc)) from exc
        spawn_env = {**os.environ, "CLAUDE_CONFIG_DIR": str(config_path)}
        long_lived = read_long_lived_token(claude_config_dir)
        if long_lived is not None:
            spawn_env["CLAUDE_CODE_OAUTH_TOKEN"] = long_lived
    prefix: list[str] = []
    if linux_user and dispatcher_mod._resolve_self_user() != linux_user:
        sudo_path = shutil.which("sudo")
        if sudo_path is None:
            raise DispatchError(f"linux_user={linux_user!r} requested but sudo not on PATH")
        env_pairs: list[str] = []
        if spawn_env is not None:
            env_pairs.append(f"CLAUDE_CONFIG_DIR={spawn_env['CLAUDE_CONFIG_DIR']}")
            if "CLAUDE_CODE_OAUTH_TOKEN" in spawn_env:
                env_pairs.append(f"CLAUDE_CODE_OAUTH_TOKEN={spawn_env['CLAUDE_CODE_OAUTH_TOKEN']}")
        prefix = [sudo_path, "-n", "-u", linux_user]
        if env_pairs:
            prefix.extend(["env", *env_pairs])
        spawn_env = None
    return spawn_env, prefix


def old_prepare(claude_config_dir: str, trust_dir: Path) -> None:
    """The ``.claude.json`` preparation ``_task_spawn`` did inline."""
    try:
        ensure_initialized(claude_config_dir or None, trust_dir)
    except TaskPathError as exc:
        raise DispatchError(str(exc)) from exc


def new_prepare(claude_config_dir: str, trust_dir: Path) -> None:
    """The backend's preparation, asked as the dispatch asks it."""
    task = Task(id="t", title="t", prompt="p", working_dir=trust_dir)
    ClaudeBackend().prepare(
        SpawnRequest(
            task=task,
            plan=SpawnPlan(ResumeStrategy.FRESH, None, "p", []),
            executable="claude",
            add_dirs=[],
            model=task.model,
            effort=task.effort,
            config_dir=claude_config_dir,
        )
    )


def _outcome(call: Any, *args: Any) -> tuple[str, Any]:
    try:
        return "returned", call(*args)
    except DispatchError as exc:
        return "DispatchError", str(exc)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    return home


def _config_dirs(tmp_path: Path) -> dict[str, str]:
    plain = tmp_path / "plain"
    plain.mkdir()
    with_token = tmp_path / "with_token"
    with_token.mkdir()
    (with_token / "oauth-token").write_text("sk-ant-oat01-abc\n", encoding="utf-8")
    empty_token = tmp_path / "empty_token"
    empty_token.mkdir()
    (empty_token / "oauth-token").write_text("  \n", encoding="utf-8")
    return {
        "default": "",
        "plain": str(plain),
        "token": str(with_token),
        "blank token": str(empty_token),
        "tilde": "~/.claude_personal",
        "missing": str(tmp_path / "unmounted"),
        "unexpandable": "~no-such-user-zz9/.claude",
    }


TOKEN_HAND_OFF = [
    "sh",
    "-c",
    'IFS= read -r CLAUDE_CODE_OAUTH_TOKEN && export CLAUDE_CODE_OAUTH_TOKEN && exec "$@"',
    "sh",
]
"""What follows the ``env`` pairs when the account has a token: the user's own ``sh`` reads it
from standard input and runs the command."""


def _without_the_pinned_home(result: tuple[str, Any]) -> tuple[str, Any]:
    """``result`` of ``_account_spawn`` with the ``HOME`` and per-task ``TMPDIR``/``TMP``/``TEMP``
    pairs that dispatch adds for another user taken out of the sudo prefix (an ``env`` left with
    nothing after it goes too)."""
    kind, value = result
    if kind != "returned":
        return result
    env, prefix, stdin = value
    if len(prefix) > 5 and prefix[4] == "env":
        prefix = [
            *prefix[:5],
            *(a for a in prefix[5:] if not a.startswith(("HOME=", "TMPDIR=", "TMP=", "TEMP="))),
        ]
        if prefix[-1] == "env":
            prefix = prefix[:-1]
    return kind, (env, prefix, stdin)


def _now_the_worker_knows_its_task(result: tuple[str, Any]) -> tuple[str, Any]:
    """The oracle's answer with TASK_ID added, as the worker's environment now has it: in the
    environment of a worker run directly, and as the first ``env`` pair of the ``sudo``
    command of one run as another user (the pair the wrapper names is all that crosses)."""
    kind, value = result
    if kind != "returned":
        return result
    env, prefix = value
    if prefix:
        pairs = prefix[5:]  # after sudo -n -u <user> [env]
        return kind, (env, [*prefix[:4], "env", "TASK_ID=t1", *pairs])
    return kind, ({**(env if env is not None else os.environ), "TASK_ID": "t1"}, prefix)


def _as_the_token_now_travels(result: tuple[str, Any]) -> tuple[str, Any]:
    """The oracle's answer with its one intended difference: the token is no longer an
    ``env`` pair of the command line (``/proc/<pid>/cmdline`` shows it to every local user)
    but the worker's standard input, read by the user's own ``sh`` before it runs the command."""
    kind, value = result
    if kind != "returned":
        return result
    env, prefix = value
    pair = next((a for a in prefix if a.startswith("CLAUDE_CODE_OAUTH_TOKEN=")), None)
    if pair is None:
        return kind, (env, prefix, None)
    return kind, (
        env,
        [*(a for a in prefix if a != pair), *TOKEN_HAND_OFF],
        pair.split("=", 1)[1] + "\n",
    )


@pytest.fixture
def bob_lives_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The home the host gives user ``bob``, the only user the grid below runs as."""
    bobs = tmp_path / "bobs-home"
    real = pwd.getpwnam
    monkeypatch.setattr(
        pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_dir=str(bobs)) if name == "bob" else real(name),
    )
    return bobs


@pytest.mark.parametrize("sudo_on_path", [True, False], ids=["sudo", "no-sudo"])
def test_the_worker_environment_and_sudo_prefix_are_what_they_were(
    tmp_path: Path,
    home: Path,
    bob_lives_in: Path,
    monkeypatch: pytest.MonkeyPatch,
    sudo_on_path: bool,
) -> None:
    """Three differences: the sudo prefix pins ``HOME``, the token is the standard input, and
    the worker's environment has ``TASK_ID``."""
    (home / ".claude_personal").mkdir()
    monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
    monkeypatch.setattr(
        shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}" if sudo_on_path else None
    )
    backend = ClaudeBackend()
    dirs = _config_dirs(tmp_path)
    users: list[str | None] = [None, "", "alice", "bob"]
    checked = 0
    for (label, config_dir), user in itertools.product(dirs.items(), users):
        got = _outcome(dispatcher_mod._account_spawn, backend, config_dir, user, "t1")
        old = _as_the_token_now_travels(
            _now_the_worker_knows_its_task(_outcome(old_account_spawn, config_dir, user))
        )
        assert _without_the_pinned_home(got) == old, (label, user)
        checked += 1
    assert checked == len(dirs) * len(users)


def test_dispatch_pins_home_for_another_user_before_anything_else_it_exports(
    tmp_path: Path, home: Path, bob_lives_in: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the worker's claude keeps its state does not depend on a sudoers policy.

    ``env_reset`` gives the target user's HOME, but a policy that keeps the caller's would
    not, so what the planner and the readers resolve (``~bob/.claude``) is where claude
    looks."""
    monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
    configs = _config_dirs(tmp_path)
    _, with_dir, _ = dispatcher_mod._account_spawn(ClaudeBackend(), configs["token"], "bob", "t1")
    assert with_dir[:7] == [
        "/usr/bin/sudo", "-n", "-u", "bob", "env", f"HOME={bob_lives_in}", "TASK_ID=t1",
    ]  # fmt: skip
    assert with_dir[7] == f"CLAUDE_CONFIG_DIR={configs['token']}"
    _, default, _ = dispatcher_mod._account_spawn(ClaudeBackend(), "", "bob", "t1")
    expected_tmp = bob_lives_in / ".ctr-tmp" / "t1"
    assert default == [
        "/usr/bin/sudo", "-n", "-u", "bob", "env", f"HOME={bob_lives_in}", "TASK_ID=t1",
        f"TMPDIR={expected_tmp}", f"TMP={expected_tmp}", f"TEMP={expected_tmp}",
    ]  # fmt: skip
    # Nothing is pinned for the supervisor's own user, which has its own HOME.
    env, prefix, stdin = dispatcher_mod._account_spawn(ClaudeBackend(), "", "alice", "t1")
    assert (env, prefix, stdin) == ({**os.environ, "TASK_ID": "t1"}, [], None)


def test_the_supervisors_own_token_does_not_cross_the_sudo_boundary(
    tmp_path: Path, home: Path, bob_lives_in: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one place the backend differs from the oracle: the supervisor's own token stays home.

    The oracle tests ``"CLAUDE_CODE_OAUTH_TOKEN" in spawn_env`` on a copy of the
    supervisor's whole environment, so a supervisor that had the variable set
    forwarded its own token to the worker of another Linux user whenever that account
    had no ``oauth-token`` file of its own: the other user's worker ran on the
    supervisor's account. The backend returns only what the account adds, so the
    token crosses ``sudo`` only when the account has one.
    """
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-supervisors-own-token")
    monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
    config = _config_dirs(tmp_path)["plain"]
    _, old_prefix = old_account_spawn(config, "bob")
    _, new_prefix, new_stdin = dispatcher_mod._account_spawn(ClaudeBackend(), config, "bob", "t1")
    assert "CLAUDE_CODE_OAUTH_TOKEN=the-supervisors-own-token" in old_prefix
    expected_tmp = bob_lives_in / ".ctr-tmp" / "t1"
    assert new_prefix == [
        "/usr/bin/sudo",
        "-n",
        "-u",
        "bob",
        "env",
        f"HOME={bob_lives_in}",
        "TASK_ID=t1",
        f"CLAUDE_CONFIG_DIR={config}",
        f"TMPDIR={expected_tmp}",
        f"TMP={expected_tmp}",
        f"TEMP={expected_tmp}",
    ]
    assert new_stdin is None
    # Without sudo the worker inherits the supervisor's environment, and its task id.
    env, _, _ = dispatcher_mod._account_spawn(ClaudeBackend(), config, None, "t1")
    assert env == {**(old_account_spawn(config, None)[0] or {}), "TASK_ID": "t1"}


def test_an_account_with_a_token_hands_it_over_on_standard_input_not_in_the_command_line(
    tmp_path: Path, home: Path, bob_lives_in: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins the case the grid above reaches: a literal expectation beside the oracle, so a
    grid that stopped reaching it would show."""
    monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
    config = _config_dirs(tmp_path)["token"]
    env, prefix, stdin = dispatcher_mod._account_spawn(ClaudeBackend(), config, "bob", "t1")
    assert env is None
    expected_tmp = bob_lives_in / ".ctr-tmp" / "t1"
    assert prefix == [
        "/usr/bin/sudo",
        "-n",
        "-u",
        "bob",
        "env",
        f"HOME={bob_lives_in}",
        "TASK_ID=t1",
        f"CLAUDE_CONFIG_DIR={config}",
        f"TMPDIR={expected_tmp}",
        f"TMP={expected_tmp}",
        f"TEMP={expected_tmp}",
        *TOKEN_HAND_OFF,
    ]
    assert stdin == "sk-ant-oat01-abc\n"
    assert not any("sk-ant-oat01-abc" in element for element in prefix)


STARTING_FILES: dict[str, str | None] = {
    "absent": None,
    "empty object": "{}",
    "not onboarded": json.dumps({"hasCompletedOnboarding": False, "projects": {}}),
    "onboarded": json.dumps(
        {
            "hasCompletedOnboarding": True,
            "projects": {"/elsewhere": {"hasTrustDialogAccepted": True}},
            "other": [1, 2],
        }
    ),
    "malformed": "{not json",
}


@pytest.mark.parametrize("starting", sorted(STARTING_FILES))
def test_preparing_an_account_leaves_what_it_always_left(
    tmp_path: Path, home: Path, starting: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    results: list[tuple[str | None, str]] = []
    for label, call in (("old", old_prepare), ("new", new_prepare)):
        config = tmp_path / f"cfg-{label}"
        config.mkdir()
        if STARTING_FILES[starting] is not None:
            (config / ".claude.json").write_text(STARTING_FILES[starting] or "", encoding="utf-8")
        call(str(config), work)
        written = config / ".claude.json"
        results.append((written.read_text(encoding="utf-8") if written.exists() else None, label))
    # The work directory's own path is in the written file, and the config directories
    # differ only in name; the files must match exactly.
    assert results[0][0] == results[1][0]


def test_preparing_the_default_account_and_a_bad_working_dir_match_too(
    tmp_path: Path, home: Path
) -> None:
    default = home / ".claude"
    default.mkdir()
    (default / ".claude.json").write_text("{}", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    old_prepare("", work)
    after_old = (default / ".claude.json").read_text(encoding="utf-8")
    (default / ".claude.json").write_text("{}", encoding="utf-8")
    new_prepare("", work)
    assert (default / ".claude.json").read_text(encoding="utf-8") == after_old
    assert json.loads(after_old)["projects"][str(work.resolve())]["hasTrustDialogAccepted"] is True
    gone = Path("~no-such-user-zz9/wt")
    with pytest.raises(TaskPathError) as new_error:
        new_prepare("", gone)
    with pytest.raises(DispatchError) as old_error:
        old_prepare("", gone)
    assert str(old_error.value) == str(new_error.value)


def test_no_backends_account_spawn_has_a_secret_in_its_command_line(
    tmp_path: Path, home: Path, bob_lives_in: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every registered backend, with an account that has a secret to give: whatever
    ``account_env`` returns, only the names the builder lists are ``NAME=value`` arguments of the
    ``sudo`` command and the token is in none of them."""
    from claude_task_runner.backends.registry import BUILTIN_SPECS, load_backend
    from claude_task_runner.config.linux_user import ENV_PAIR_NAMES

    monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
    config = _config_dirs(tmp_path)["token"]
    for name in BUILTIN_SPECS:
        backend = load_backend(name)
        if getattr(backend, "requires_linux_user", False):
            continue  # exercised in test_agy_isolation with the agy account
        _, prefix, _ = dispatcher_mod._account_spawn(backend, config, "bob", "t1")
        pairs: list[str] = []
        for element in prefix[prefix.index("env") + 1 :]:
            key, sep, _value = element.partition("=")
            if not sep:
                break  # the end of the env wrapper's NAME=value arguments
            pairs.append(key)
        assert pairs and set(pairs) <= ENV_PAIR_NAMES, (name, pairs)
        assert not [e for e in prefix if "sk-ant-oat01-abc" in e], name


class _AddsToTheEnvironment(ClaudeBackend):
    """A backend whose account environment holds whatever a test says."""

    def __init__(self, additions: dict[str, str]) -> None:
        self.additions = additions

    def account_env(self, config_dir: str) -> dict[str, str]:
        return dict(self.additions)


class TestWhatABackendMayAddForAnotherUsersWorker:
    """The ``sudo`` command carries an exact list of names as arguments and an exact list as
    secrets; a backend that returns another name has the task parked with the reason, not the
    name put on a command line or exported by the user's shell."""

    @pytest.fixture(autouse=True)
    def _another_user(self, bob_lives_in: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")

    @staticmethod
    def _spawn(additions: dict[str, str]) -> Any:
        return dispatcher_mod._account_spawn(_AddsToTheEnvironment(additions), "", "bob", "t1")

    @pytest.mark.parametrize("name", ["MAX_TOKENS", "GITLAB_PAT", "PATH", "LD_PRELOAD"])
    def test_a_name_that_is_not_listed_parks_the_dispatch_and_says_so(self, name: str) -> None:
        with pytest.raises(DispatchError, match=rf"{name} may not be given on the command line"):
            self._spawn({name: "v"})

    def test_the_listed_secret_goes_on_the_input_and_the_rest_is_not_touched(self) -> None:
        _, prefix, stdin = self._spawn(
            {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-abc", "CLAUDE_CONFIG_DIR": "/x"}
        )
        assert stdin == "sk-ant-oat01-abc\n"
        assert "CLAUDE_CONFIG_DIR=/x" in prefix
        assert not [e for e in prefix if "sk-ant-oat01-abc" in e]

    def test_a_secret_that_cannot_be_one_line_parks_the_dispatch(self) -> None:
        with pytest.raises(DispatchError, match="line break or a NUL"):
            self._spawn({"CLAUDE_CODE_OAUTH_TOKEN": "a\nb"})
