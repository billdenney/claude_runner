"""An agy worker runs as its own Linux user, and nothing of the operator's reaches it.

ADR-0045 section 8.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from claude_task_runner.backends.agy import AgyBackend
from claude_task_runner.backends.agy.doctor import (
    _python_problem,
    check_agy_binary,
    check_agy_guard,
    check_agy_isolation,
    check_agy_models,
)
from claude_task_runner.backends.agy.settings import AgySettings
from claude_task_runner.backends.base import BackendUnavailable
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.config import linux_user as linux_user_mod
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.doctor.checks import CheckStatus
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import DispatchError

from .test_agy_guard import STUB_GUARD

SECRETS = {
    "GITLAB_PAT": "glpat-0123456789",
    "GH_TOKEN": "ghp_0123456789",
    "GITHUB_TOKEN": "ghs_0123456789",
    "ANTHROPIC_API_KEY": "sk-ant-api-0123456789",
    "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-0123456789",
    "HP_LLM_API_KEY": "hp-0123456789",
}


@pytest.fixture(autouse=True)
def supervisor_is_alice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux_user_mod, "current_username", lambda: "alice")
    monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")


def _settings(tmp_path: Path, **account: Any) -> Settings:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    skills = tmp_path / "skills"
    for name in ("agent-stop-and-ask", "agent-bash-patterns"):
        (skills / name).mkdir(parents=True, exist_ok=True)
        (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
    (tmp_path / "agyhome").mkdir(exist_ok=True)
    data = load_defaults()
    data["accounts"] = [
        {
            "name": "ag",
            "backend": "agy",
            "config_dir": str(tmp_path / "agyhome"),
            "linux_user": "agyuser",
            **account,
        }
    ]
    data["backends"] = {
        "agy": {
            "enabled": True,
            "git_guard": str(guard),
            "skills_source": str(skills),
            "state_dir": str(tmp_path / "state"),
        }
    }
    return Settings.model_validate(data)


class TestAnAccountNeedsItsOwnUser:
    def test_one_with_a_user_and_a_home_is_accepted_and_made_a_pool_account_each(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(tmp_path)
        assert [(a.name, a.linux_user) for a in settings.accounts] == [
            ("ag.3p", "agyuser"),
            ("ag.gemini", "agyuser"),
        ]

    def test_without_a_linux_user_it_is_refused_naming_the_account_and_the_runbook(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError) as raised:
            _settings(tmp_path, linux_user=None)
        text = str(raised.value)
        assert "account 'ag' uses backend 'agy'" in text
        assert "set linux_user" in text
        assert "docs/runbook.md, 'Adding an agy account'" in text
        assert "ag.3p" not in text  # the name the operator wrote, not the expanded one

    def test_a_pinned_pool_account_is_named_as_written(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"account 'ag' uses backend 'agy'"):
            _settings(tmp_path, linux_user=None, pool="3p", name="ag.3p")

    def test_without_a_home_it_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"set config_dir to the home directory of 'agyuser'"):
            _settings(tmp_path, config_dir="")

    def test_claude_needs_none(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "c", "config_dir": ""}]
        assert Settings.model_validate(data).accounts[0].linux_user is None
        assert ClaudeBackend.requires_linux_user is False
        assert AgyBackend.requires_linux_user is True


class TestTheWorkersEnvironment:
    """The supervisor's tokens must not cross to the worker: only ``HOME`` and ``TASK_ID`` do."""

    def _spawn(self, tmp_path: Path, linux_user: str | None) -> Any:
        return dispatcher_mod._account_spawn(
            AgyBackend(), str(tmp_path / "agyhome"), linux_user, "t1"
        )

    def test_only_home_crosses_sudo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "agyhome").mkdir()
        for name, value in SECRETS.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        env, prefix, stdin = self._spawn(tmp_path, "agyuser")
        assert env is None
        assert stdin is None
        expected_tmp = tmp_path / "agyhome" / ".ctr-tmp" / "t1"
        assert prefix == [
            "/usr/bin/sudo",
            "-n",
            "-u",
            "agyuser",
            "env",
            f"HOME={tmp_path / 'agyhome'}",
            "TASK_ID=t1",
            f"TMPDIR={expected_tmp}",
            f"TMP={expected_tmp}",
            f"TEMP={expected_tmp}",
        ]
        everything = " ".join(prefix)
        assert not [v for v in SECRETS.values() if v in everything]

    def test_the_argv_carries_none_of_them_either(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.backends.agy.root import ensure_root
        from claude_task_runner.backends.agy.settings import agy_settings
        from claude_task_runner.backends.base import SpawnRequest
        from claude_task_runner.queue.schema import Task
        from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan

        settings = _settings(tmp_path)
        for name, value in SECRETS.items():
            monkeypatch.setenv(name, value)
        task = Task(
            id="t",
            title="t",
            prompt="Do it",
            model="claude-opus-5-5",
            effort="high",
            needs_capabilities=[],
        )
        request = SpawnRequest(
            task=task,
            plan=SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, []),
            executable="/usr/local/bin/agy",
            add_dirs=[Path("/queue")],
            model="claude-opus-5-5",
            effort="high",
            config_dir=str(tmp_path / "agyhome"),
            account="ag.3p",
            settings=settings,
            linux_user="agyuser",
        )
        ensure_root(agy_settings(settings.backends["agy"]), "ag.3p", str(tmp_path / "agyhome"))
        argv = AgyBackend().build_argv(request)
        assert not [v for v in SECRETS.values() if v in " ".join(argv)]
        # The pair the dispatch resolved is the pair the worker is started with.
        assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
        assert argv[argv.index("--effort") + 1] == "high"

    def test_a_worker_without_a_separate_user_is_not_started(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "agyhome").mkdir()
        monkeypatch.setenv("GITLAB_PAT", SECRETS["GITLAB_PAT"])
        for user in (None, "", "alice"):
            with pytest.raises(DispatchError, match=r"runs its workers as a separate Linux user"):
                self._spawn(tmp_path, user)

    def test_claude_is_unchanged_by_the_check(self, tmp_path: Path) -> None:
        env, prefix, stdin = dispatcher_mod._account_spawn(ClaudeBackend(), "", None, "t1")
        assert (prefix, stdin) == ([], None)
        assert env is not None and env["TASK_ID"] == "t1"

    def test_a_home_that_is_not_there_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(BackendUnavailable, match=r"does not exist"):
            AgyBackend().account_env(str(tmp_path / "gone"))
        with pytest.raises(BackendUnavailable, match=r"config_dir is its worker user's home"):
            AgyBackend().account_env("")


class TestSessionsOfAnotherUser:
    def test_the_users_own_test_answers_whether_a_conversation_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[list[str]] = []

        def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            answer = "yes" if "present-id" in cmd[-1] else "no"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{answer}\n", stderr="")

        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(subprocess, "run", run)
        home = tmp_path / "agyhome"
        assert AgyBackend().session_exists("present-id", str(home), "agyuser") is True
        assert AgyBackend().session_exists("absent-id", str(home), "agyuser") is False
        target = str(home / ".gemini/antigravity-cli/conversations/present-id.db")
        assert calls[0][:4] == ["/usr/bin/sudo", "-n", "-u", "agyuser"]
        assert calls[0][4:6] == ["sh", "-c"]
        assert calls[0][-3:] == ["sh", "-f", target]

    def test_a_sudo_that_refuses_is_not_read_as_the_answer_no(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``sudo`` exits 1 when it refuses, as ``test`` does when it says no: only the
        printed answer is one, so the refusal is logged as not asked."""
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **k: subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="sudo: a password is required\n"
            ),
        )
        with caplog.at_level("DEBUG", logger="claude_task_runner.backends.agy"):
            assert AgyBackend().session_exists("id", str(tmp_path), "agyuser") is False
        assert any("could not be asked" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("bad", ["", "../etc/passwd", "a/b", "a b", ".x", "x" * 200])
    def test_an_id_that_is_not_an_id_is_not_looked_up(self, tmp_path: Path, bad: str) -> None:
        assert AgyBackend().session_exists(bad, str(tmp_path), "agyuser") is False

    def test_no_sudo_or_a_failing_sudo_is_no_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: None)
        assert AgyBackend().session_exists("id", str(tmp_path), "agyuser") is False
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")

        def boom(*a: Any, **k: Any) -> Any:
            raise subprocess.TimeoutExpired("sudo", 10)

        monkeypatch.setattr(subprocess, "run", boom)
        assert AgyBackend().session_exists("id", str(tmp_path), "agyuser") is False

    def test_the_supervisors_own_user_reads_the_file_directly(self, tmp_path: Path) -> None:
        conversations = tmp_path / ".gemini/antigravity-cli/conversations"
        conversations.mkdir(parents=True)
        (conversations / "abc.db").write_text("x")
        assert AgyBackend().session_exists("abc", str(tmp_path), "alice") is True
        assert AgyBackend().session_exists("nope", str(tmp_path), None) is False


class _Asked:
    """Answers what the doctor asks as the agy user, from tables.

    ``sudo -n -u <user> true`` (the canary), ``... sh -c <script> sh <flag> <path>`` (the
    answer is ``yes`` or ``no`` on stdout) and ``... find <dir> -writable -print -quit``.
    """

    def __init__(
        self,
        answers: dict[tuple[str, str], bool],
        default: bool = False,
        *,
        writable_in: dict[str, str] | None = None,
        canary: subprocess.CompletedProcess[str] | Exception | None = None,
        reach: Callable[[str], bool] | None = None,
    ) -> None:
        self.reach = reach
        self.answers = answers
        self.default = default
        self.writable_in = writable_in or {}
        self.canary = canary
        self.asked: list[tuple[str, str]] = []
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        tail = cmd[4:]  # after ``sudo -n -u <user>``
        if tail == ["true"]:
            if isinstance(self.canary, Exception):
                raise self.canary
            return self.canary or subprocess.CompletedProcess(cmd, 0, "", "")
        if tail[0] == "find":
            self.asked.append(("find", tail[1]))
            return subprocess.CompletedProcess(cmd, 0, self.writable_in.get(tail[1], ""), "")
        assert tail[:2] == ["sh", "-c"], cmd
        flag, path = tail[-2], tail[-1]
        self.asked.append((flag, path))
        # The user must read and enter what leads to its roots, so those are yes unless a
        # table entry says otherwise; every other question is the default's.
        leads = flag in ("-r", "-x") and self.reach is not None and self.reach(path)
        fallback = True if leads else self.default
        yes = self.answers.get((flag, path), fallback)
        return subprocess.CompletedProcess(cmd, 0, "yes\n" if yes else "no\n", "")


class TestTheDoctorsIsolationCheck:
    @pytest.fixture
    def world(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
        home = tmp_path / "operator"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / ".credentials.json").write_text("{}")
        (home / ".ssh").mkdir()
        monkeypatch.setenv("HOME", str(home))
        repo = tmp_path / "repo"
        (repo / ".git" / "hooks").mkdir(parents=True)
        (repo / ".git" / "config").write_text("")
        state = tmp_path / "state"
        (state / "ag.3p" / "root-abc").mkdir(parents=True)
        agy = tmp_path / "opt" / "bin" / "agy"
        agy.parent.mkdir(parents=True)
        agy.write_text("#!/bin/sh\n")
        monkeypatch.setattr(
            "shutil.which", lambda name, *a, **k: str(agy) if name == "agy" else f"/usr/bin/{name}"
        )
        return {"home": home, "repo": repo, "state": state, "agy": agy}

    def _check(
        self,
        tmp_path: Path,
        world: dict[str, Path],
        answers: dict[tuple[str, str], bool],
        *,
        repos: bool = True,
        **kwargs: Any,
    ) -> Any:
        settings = _settings(tmp_path)
        table = dict(settings.backends["agy"])
        table["operator_repos"] = [str(world["repo"])] if repos else []
        settings = settings.model_copy(update={"backends": {"agy": table}})
        state = str(world["state"])
        ask = _Asked(
            {**answers},
            reach=lambda path: (
                path.startswith(state) or state.startswith(path.rstrip("/") + "/") or path == "/"
            ),
            **kwargs,
        )
        return check_agy_isolation(settings, run=ask), ask

    def test_a_user_that_reads_the_roots_and_writes_nothing_of_the_operators_passes(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        got, ask = self._check(tmp_path, world, {})
        assert (got.status, got.detail.split(" reads")[0]) == (CheckStatus.PASS, "agyuser")
        asked = set(ask.asked)
        assert ("-w", str(world["state"])) in asked
        assert ("-w", str(world["state"] / "ag.3p")) in asked
        assert ("-w", str(world["state"] / "ag.3p" / "root-abc")) in asked
        assert ("-r", str(world["home"] / ".claude" / ".credentials.json")) in asked
        # The whole repository is searched for anything the user can write, not named paths.
        assert ("find", str(world["repo"])) in asked
        assert ask.commands[0][-1] == "true"  # the canary comes first

    def test_every_directory_above_the_state_directory_is_asked_about_up_to_the_root(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        _, ask = self._check(tmp_path, world, {})
        written = {path for flag, path in ask.asked if flag == "-w"}
        # A sticky parent (``/tmp`` on most hosts) is left out: its entries cannot be
        # renamed by another user. Which parents are sticky depends on where tmp_path is.
        for parent in world["state"].parents:
            sticky = bool(parent.stat().st_mode & stat.S_ISVTX)
            assert (str(parent) in written) is not sticky, parent
        assert "/" in written

    def test_a_sticky_directory_above_it_is_not_one_the_user_can_rename_in(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        tmp_path.chmod(0o1777)
        _, ask = self._check(tmp_path, world, {})
        written = {path for flag, path in ask.asked if flag == "-w"}
        assert str(tmp_path) not in written
        assert str(world["state"]) in written

    @pytest.mark.parametrize(
        ("answer", "named"),
        [
            (("-r", "CRED"), "can read"),
            (("-w", "STATE"), "can write"),
            (("-w", "PARENT"), "can write"),
            (("-w", "GRANDPARENT"), "can write"),
            (("-w", "ACCOUNT"), "can write"),
            (("-w", "ROOT"), "can write"),
            (("-w", "PYTHON"), "the hook's python"),
            (("-w", "PYTHONDIR"), "the hook's python"),
            (("-w", "BASH"), "the guard's bash"),
            (("-w", "AGY"), "the agy binary"),
            (("-w", "AGYDIR"), "the agy binary"),
        ],
    )
    def test_each_way_through_is_a_fail_that_names_it(
        self, tmp_path: Path, world: dict[str, Path], answer: tuple[str, str], named: str
    ) -> None:
        paths = {
            "CRED": world["home"] / ".claude" / ".credentials.json",
            "STATE": world["state"],
            "PARENT": world["state"].parent,
            "GRANDPARENT": world["state"].parent.parent,
            "ACCOUNT": world["state"] / "ag.3p",
            "ROOT": world["state"] / "ag.3p" / "root-abc",
            "PYTHON": Path("/usr/bin/python3"),
            "PYTHONDIR": Path("/usr/bin"),
            "BASH": Path("/bin/bash"),
            "AGY": world["agy"],
            "AGYDIR": world["agy"].parent,
        }
        flag, key = answer
        got, _ = self._check(tmp_path, world, {(flag, str(paths[key])): True})
        assert got.status is CheckStatus.FAIL
        assert named in got.remediation and str(paths[key]) in got.remediation
        assert "docs/runbook.md" in got.remediation

    def test_anything_writable_in_an_operator_repository_is_a_fail(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        deep = str(world["repo"] / ".git" / "modules" / "x" / "hooks" / "post-checkout")
        got, _ = self._check(tmp_path, world, {}, writable_in={str(world["repo"]): deep + "\n"})
        assert got.status is CheckStatus.FAIL
        assert deep in got.remediation
        assert "could plant code that runs as the operator" in got.remediation

    def test_a_user_that_cannot_read_the_hook_roots_is_a_fail(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        settings = _settings(tmp_path)
        got = check_agy_isolation(settings, run=_Asked({}, default=False))
        assert got.status is CheckStatus.FAIL
        assert "cannot read" in got.remediation
        assert "cannot enter" in got.remediation

    def test_the_supervisors_own_user_is_a_fail(
        self, tmp_path: Path, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "agyuser")
        got = check_agy_isolation(_settings(tmp_path), run=_Asked({}))
        assert got.status is CheckStatus.FAIL
        assert "nothing separates the worker from the operator" in got.remediation

    def test_no_repositories_named_is_a_fail_that_says_so(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        got, _ = self._check(tmp_path, world, {}, repos=False)
        assert got.status is CheckStatus.FAIL
        assert "operator_repos is empty" in got.remediation

    def test_a_repository_that_is_not_there_is_not_checked_and_so_a_fail(
        self, tmp_path: Path, world: dict[str, Path]
    ) -> None:
        import shutil

        shutil.rmtree(world["repo"])
        got, _ = self._check(tmp_path, world, {})
        assert got.status is CheckStatus.FAIL
        assert f"not checked: operator_repos names {world['repo']}, which is not a directory" in (
            got.remediation
        )


class TestWhenTheUserCannotBeAsked:
    """``sudo`` exits 1 when it refuses, as ``test`` does when it says no: a refusal is
    never read as an answer."""

    @pytest.fixture(autouse=True)
    def _which(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setenv("HOME", str(tmp_path / "operator"))

    def _settings_with_repo(self, tmp_path: Path) -> Settings:
        (tmp_path / "repo").mkdir(exist_ok=True)
        creds = tmp_path / "operator" / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text("{}")
        settings = _settings(tmp_path)
        table = dict(settings.backends["agy"])
        table["operator_repos"] = [str(tmp_path / "repo")]
        table["unreadable_paths"] = ["~/.claude/.credentials.json"]
        return settings.model_copy(update={"backends": {"agy": table}})

    @pytest.mark.parametrize(
        ("canary", "named"),
        [
            (subprocess.CompletedProcess([], 1, "", "sudo: a password is required\n"), "password"),
            (subprocess.TimeoutExpired(["sudo"], 15), "did not answer"),
            (FileNotFoundError("sudo"), "could not run"),
        ],
        ids=["refused", "timeout", "no-sudo"],
    )
    def test_a_sudo_that_does_not_work_is_a_fail_and_no_probe_is_made(
        self, tmp_path: Path, canary: Any, named: str
    ) -> None:
        ask = _Asked({}, canary=canary)
        got = check_agy_isolation(self._settings_with_repo(tmp_path), run=ask)
        assert got.status is CheckStatus.FAIL
        assert "agyuser: sudo -n -u agyuser true" in got.remediation
        assert named in got.remediation
        assert len(ask.commands) == 1

    def test_a_probe_that_is_refused_midway_is_not_read_as_a_no(self, tmp_path: Path) -> None:
        def refuse_after_canary(cmd: list[str], **kwargs: Any) -> Any:
            if cmd[4:] == ["true"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required\n")

        got = check_agy_isolation(self._settings_with_repo(tmp_path), run=refuse_after_canary)
        assert got.status is CheckStatus.FAIL
        assert "not checked: agyuser: could not ask about" in got.remediation

    def test_an_answer_that_is_neither_yes_nor_no_is_not_an_answer(self, tmp_path: Path) -> None:
        def odd(cmd: list[str], **kwargs: Any) -> Any:
            if cmd[4:] == ["true"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "maybe\n", "")

        got = check_agy_isolation(self._settings_with_repo(tmp_path), run=odd)
        assert got.status is CheckStatus.FAIL
        assert "not checked" in got.remediation

    def test_find_that_complains_only_of_directories_it_cannot_enter_found_nothing_writable(
        self, tmp_path: Path
    ) -> None:
        def run(cmd: list[str], **kwargs: Any) -> Any:
            tail = cmd[4:]
            if tail == ["true"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if tail[0] == "find":
                return subprocess.CompletedProcess(
                    cmd, 1, "", "find: '/r/private': Permission denied\n"
                )
            reads = tail[-2] in ("-r", "-x") and not tail[-1].endswith(".credentials.json")
            return subprocess.CompletedProcess(cmd, 0, "yes\n" if reads else "no\n", "")

        got = check_agy_isolation(self._settings_with_repo(tmp_path), run=run)
        assert got.status is CheckStatus.PASS, got.remediation

    def test_find_that_fails_for_another_reason_is_not_an_answer(self, tmp_path: Path) -> None:
        def run(cmd: list[str], **kwargs: Any) -> Any:
            tail = cmd[4:]
            if tail == ["true"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if tail[0] == "find":
                return subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required\n")
            reads = tail[-2] in ("-r", "-x") and not tail[-1].endswith(".credentials.json")
            return subprocess.CompletedProcess(cmd, 0, "yes\n" if reads else "no\n", "")

        got = check_agy_isolation(self._settings_with_repo(tmp_path), run=run)
        assert got.status is CheckStatus.FAIL
        assert "could not look for writable paths under" in got.remediation


class TestTheCredentialPatterns:
    @pytest.fixture
    def passing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
        (tmp_path / "state").mkdir()
        (tmp_path / "repo").mkdir()
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setenv("HOME", str(tmp_path / "operator"))
        settings = _settings(tmp_path)
        table = dict(settings.backends["agy"])
        table["operator_repos"] = [str(tmp_path / "repo")]
        table["unreadable_paths"] = ["~/.claude*/.credentials.json", "~/nothing-here/*"]
        return settings.model_copy(update={"backends": {"agy": table}})

    def test_a_pattern_that_matches_nothing_is_named_while_another_was_checked(
        self, tmp_path: Path, passing: Settings
    ) -> None:
        creds = tmp_path / "operator" / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True)
        creds.write_text("{}")
        state = str(tmp_path / "state")
        got = check_agy_isolation(
            passing,
            run=_Asked({}, reach=lambda p: p.startswith(state) or state.startswith(p.rstrip("/"))),
        )
        assert got.status is CheckStatus.PASS, got.remediation
        assert "unreadable_paths matched nothing for: ~/nothing-here/*" in got.detail

    def test_when_no_pattern_matches_the_credential_check_checked_nothing(
        self, tmp_path: Path, passing: Settings
    ) -> None:
        state = str(tmp_path / "state")
        got = check_agy_isolation(
            passing,
            run=_Asked({}, reach=lambda p: p.startswith(state) or state.startswith(p.rstrip("/"))),
        )
        assert got.status is CheckStatus.WARN
        assert "no credential was checked" in got.detail
        assert "no entry matched a file: ~/.claude*/.credentials.json, ~/nothing-here/*" in (
            got.detail
        )

    def test_no_pattern_at_all_is_the_same_warning(self, tmp_path: Path, passing: Settings) -> None:
        table = {**passing.backends["agy"], "unreadable_paths": []}
        settings = passing.model_copy(update={"backends": {"agy": table}})
        state = str(tmp_path / "state")
        got = check_agy_isolation(
            settings,
            run=_Asked({}, reach=lambda p: p.startswith(state) or state.startswith(p.rstrip("/"))),
        )
        assert got.status is CheckStatus.WARN
        assert "none is configured" in got.detail

    def test_a_pattern_that_matches_is_not(self, tmp_path: Path, passing: Settings) -> None:
        creds = tmp_path / "operator" / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True)
        creds.write_text("{}")
        ask = _Asked({("-r", str(tmp_path / "state")): True, ("-x", str(tmp_path / "state")): True})
        got = check_agy_isolation(passing, run=ask)
        assert "matched nothing for: ~/.claude" not in got.detail
        assert ("-r", str(creds)) in ask.asked


def test_no_agy_account_has_nothing_to_check(tmp_path: Path) -> None:
    data = load_defaults()
    data["accounts"] = [{"name": "c", "config_dir": ""}]
    got = check_agy_isolation(Settings.model_validate(data), run=_Asked({}))
    assert (got.status, got.detail) == (CheckStatus.PASS, "no agy account")


class TestThePolicyFileIsTheOperators:
    """An agy worker's home may be one the supervisor cannot enter, and the worker could
    write the policy that throttles it: ``runner-account.toml`` is read from below the
    operator-owned state directory, preferring each pool account's own file and falling
    back to the block directory."""

    def test_the_pool_accounts_of_a_block_read_the_blocks_directory(self, tmp_path: Path) -> None:
        from claude_task_runner.config.loader import account_policy_dir, resolve_accounts

        settings = _settings(tmp_path)
        block_dir = tmp_path / "state" / "ag"
        block_dir.mkdir(parents=True)
        (block_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 3\n", encoding="utf-8"
        )
        assert {account_policy_dir(settings, a.name) for a in settings.accounts} == {str(block_dir)}
        got = resolve_accounts(settings)
        assert got.broken == ()
        assert [a.policy.concurrency.max_concurrency for a in got.accounts] == [3, 3]

    def test_pool_account_with_own_policy_file_overrides_block_directory(
        self, tmp_path: Path
    ) -> None:
        from claude_task_runner.config.loader import account_policy_dir, resolve_accounts
        from claude_task_runner.doctor.checks import check_account_policies

        settings = _settings(tmp_path)
        block_dir = tmp_path / "state" / "ag"
        block_dir.mkdir(parents=True)
        (block_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 3\n", encoding="utf-8"
        )
        gemini_dir = tmp_path / "state" / "ag.gemini"
        gemini_dir.mkdir(parents=True)
        (gemini_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 2\n", encoding="utf-8"
        )

        by_name = {a.name: a for a in settings.accounts}
        assert AgyBackend().policy_dir(by_name["ag.gemini"], settings) == str(gemini_dir)
        assert AgyBackend().policy_dir(by_name["ag.3p"], settings) == str(block_dir)
        assert account_policy_dir(settings, "ag.gemini") == str(gemini_dir)
        assert account_policy_dir(settings, "ag.3p") == str(block_dir)

        got = resolve_accounts(settings)
        assert got.broken == ()
        assert [(a.name, a.policy.concurrency.max_concurrency) for a in got.accounts] == [
            ("ag.3p", 3),
            ("ag.gemini", 2),
        ]

        doctor = check_account_policies(settings)
        assert doctor.status is CheckStatus.PASS
        assert doctor.detail == (
            "ag.3p: max_concurrency=3, day=inherit/inherit, "
            "night=inherit/inherit@[inherit-inherit], week early=inherit/eow=inherit@inherit "
            f"({block_dir / 'runner-account.toml'}) | "
            "ag.gemini: max_concurrency=2, day=inherit/inherit, "
            "night=inherit/inherit@[inherit-inherit], week early=inherit/eow=inherit@inherit "
            f"({gemini_dir / 'runner-account.toml'})"
        )

    def test_pool_account_with_own_policy_file_without_block_directory(
        self, tmp_path: Path
    ) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        settings = _settings(tmp_path)
        gemini_dir = tmp_path / "state" / "ag.gemini"
        gemini_dir.mkdir(parents=True)
        (gemini_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 2\n", encoding="utf-8"
        )

        by_name = {a.name: a for a in settings.accounts}
        assert AgyBackend().policy_dir(by_name["ag.gemini"], settings) == str(gemini_dir)
        assert AgyBackend().policy_dir(by_name["ag.3p"], settings) == ""

        got = resolve_accounts(settings)
        assert got.broken == ()
        assert [(a.name, a.policy.concurrency.max_concurrency) for a in got.accounts] == [
            ("ag.3p", 1),
            ("ag.gemini", 2),
        ]

    def test_pool_account_with_own_directory_but_no_file_falls_back_to_block(
        self, tmp_path: Path
    ) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        settings = _settings(tmp_path)
        gemini_dir = tmp_path / "state" / "ag.gemini"
        (gemini_dir / "root-0123456789abcdef").mkdir(parents=True)
        by_name = {a.name: a for a in settings.accounts}

        # Own directory exists without runner-account.toml and no block directory -> defaults.
        assert AgyBackend().policy_dir(by_name["ag.gemini"], settings) == ""

        # Once the block directory holds a policy, the pool account falls back to it.
        block_dir = tmp_path / "state" / "ag"
        block_dir.mkdir(parents=True)
        (block_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 4\n", encoding="utf-8"
        )
        assert AgyBackend().policy_dir(by_name["ag.gemini"], settings) == str(block_dir)
        got = resolve_accounts(settings)
        assert got.broken == ()
        assert [(a.name, a.policy.concurrency.max_concurrency) for a in got.accounts] == [
            ("ag.3p", 4),
            ("ag.gemini", 4),
        ]

    def test_pool_account_with_no_own_directory(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        by_name = {a.name: a for a in settings.accounts}
        state = tmp_path / "state"
        state.mkdir()

        assert not (state / "ag.3p").exists()
        assert AgyBackend().policy_dir(by_name["ag.3p"], settings) == ""

        block_dir = state / "ag"
        block_dir.mkdir()
        assert AgyBackend().policy_dir(by_name["ag.3p"], settings) == str(block_dir)

    def test_account_with_no_pool_is_unaffected(self, tmp_path: Path) -> None:
        from claude_task_runner.config.schema import AccountSettings

        settings = _settings(tmp_path)
        unpooled = AccountSettings(
            name="ag",
            backend="agy",
            config_dir=str(tmp_path / "agyhome"),
            linux_user="agyuser",
            pool=None,
        )
        block_dir = tmp_path / "state" / "ag"

        assert AgyBackend().policy_dir(unpooled, settings) == ""
        block_dir.mkdir(parents=True)
        assert AgyBackend().policy_dir(unpooled, settings) == str(block_dir)
        (block_dir / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 5\n", encoding="utf-8"
        )
        assert AgyBackend().policy_dir(unpooled, settings) == str(block_dir)

    def test_missing_state_directory_returns_empty(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        assert not (tmp_path / "state").exists()
        assert [AgyBackend().policy_dir(a, settings) for a in settings.accounts] == ["", ""]

    def test_unusable_state_directory_returns_empty(self, tmp_path: Path) -> None:
        # Unexpandable ~user path (RootError).
        data = load_defaults()
        data["accounts"] = [
            {
                "name": "ag",
                "backend": "agy",
                "config_dir": str(tmp_path / "agyhome"),
                "linux_user": "agyuser",
            }
        ]
        data["backends"] = {
            "agy": {
                "enabled": True,
                "state_dir": "~no-such-user-zz9/state",
            }
        }
        bad_user_settings = Settings.model_validate(data)
        assert [
            AgyBackend().policy_dir(a, bad_user_settings) for a in bad_user_settings.accounts
        ] == ["", ""]

        # state_dir is a regular file, not a directory.
        file_state = tmp_path / "state"
        file_state.write_text("not a directory", encoding="utf-8")
        file_settings = _settings(tmp_path)
        assert [AgyBackend().policy_dir(a, file_settings) for a in file_settings.accounts] == [
            "",
            "",
        ]

        # state_dir is a directory the supervisor cannot search (PermissionError).
        if os.geteuid() != 0:
            locked = tmp_path / "locked_state"
            (locked / "ag").mkdir(parents=True)
            (locked / "ag" / "runner-account.toml").write_text(
                "[concurrency]\nmax_concurrency = 3\n", encoding="utf-8"
            )
            (locked / "ag.gemini").mkdir(parents=True)
            (locked / "ag.gemini" / "runner-account.toml").write_text(
                "[concurrency]\nmax_concurrency = 2\n", encoding="utf-8"
            )
            data["backends"]["agy"]["state_dir"] = str(locked)
            locked_settings = Settings.model_validate(data)
            locked.chmod(0o000)
            try:
                assert [
                    AgyBackend().policy_dir(a, locked_settings) for a in locked_settings.accounts
                ] == ["", ""]
            finally:
                locked.chmod(0o755)

    def test_the_workers_home_is_not_read(self, tmp_path: Path) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        settings = _settings(tmp_path)
        (tmp_path / "agyhome" / "runner-account.toml").write_text(
            "[concurrency]\nmax_concurrency = 9\n", encoding="utf-8"
        )
        assert [
            a.policy.concurrency.max_concurrency for a in resolve_accounts(settings).accounts
        ] == [
            1,
            1,
        ]

    def test_no_directory_means_the_defaults_not_a_broken_account(self, tmp_path: Path) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        got = resolve_accounts(_settings(tmp_path))
        assert got.broken == ()
        assert len(got.accounts) == 2

    def test_a_home_the_supervisor_cannot_enter_is_not_a_broken_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        settings = _settings(tmp_path)
        home = tmp_path / "agyhome"
        home.chmod(0o000)
        try:
            got = resolve_accounts(settings)
        finally:
            home.chmod(0o755)
        assert got.broken == ()


class TestAnEntryThatNamesNoPath:
    """``~nouser`` and the like name no path. Settings refuse them at load, and the doctor
    reports one that got through, instead of skipping it and passing having looked at nothing."""

    BAD = "~no-such-user-zz9/id_rsa"

    @pytest.mark.parametrize("field", ["unreadable_paths", "operator_repos", "read_roots"])
    def test_the_settings_refuse_it(self, tmp_path: Path, field: str) -> None:
        from claude_task_runner.backends.agy.settings import AgySettings

        with pytest.raises(ValueError, match=rf"{field}: .*no-such-user-zz9"):
            AgySettings.model_validate({field: [self.BAD]})

    def test_the_doctor_fails_on_an_unreadable_path_entry_it_was_given(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(tmp_path)
        table = dict(settings.backends["agy"])
        (tmp_path / "repo").mkdir()
        table["operator_repos"] = [str(tmp_path / "repo")]
        # Built without validation, as a test or a bug could.
        agy = AgySettings.model_construct(**{**table, "unreadable_paths": [self.BAD]})
        patched = settings.model_copy(update={"backends": {"agy": agy.model_dump()}})
        with patch("claude_task_runner.backends.agy.doctor.agy_settings", lambda _t: agy):
            got = check_agy_isolation(patched, run=_Asked({}))
        assert got.status is CheckStatus.FAIL
        assert "unreadable_paths entry cannot be resolved" in got.remediation
        assert "no-such-user-zz9" in got.remediation

    def test_the_doctor_fails_on_an_operator_repos_entry_it_was_given_instead_of_crashing(
        self, tmp_path: Path
    ) -> None:
        settings = _settings(tmp_path)
        agy = AgySettings.model_construct(
            **{**dict(settings.backends["agy"]), "operator_repos": [self.BAD]}
        )
        with patch("claude_task_runner.backends.agy.doctor.agy_settings", lambda _t: agy):
            got = check_agy_isolation(settings, run=_Asked({}))
        assert got.status is CheckStatus.FAIL
        assert "operator_repos entry cannot be resolved" in got.remediation
        assert "operator_repos is empty" not in got.remediation  # one was given


class TestASameUserAccountIsBroken:
    """No worker ever runs as the supervisor's own user for a backend that needs its own;
    the account says so when the supervisor starts, and is not chosen."""

    def test_resolve_accounts_marks_it_broken_naming_why(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "agyuser")
        got = resolve_accounts(_settings(tmp_path))
        assert got.accounts == ()
        assert {b.name for b in got.broken} == {"ag.3p", "ag.gemini"}
        [first, *_] = got.broken
        assert first.cause == "sudo" and first.transient is False
        assert first.error == (
            "the agy backend runs its workers as their own Linux user, and "
            "linux_user='agyuser' is none or the supervisor's own"
        )

    def test_another_user_is_fine(self, tmp_path: Path) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        got = resolve_accounts(_settings(tmp_path))  # the supervisor is "alice" here
        assert got.broken == () and len(got.accounts) == 2

    def test_the_same_file_loads_whoever_loads_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "agyuser")
        assert len(_settings(tmp_path).accounts) == 2  # settings do not depend on the user

    def test_a_claude_account_run_as_the_supervisors_own_user_is_not_broken(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.config.loader import resolve_accounts

        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "svc")
        data = load_defaults()
        data["accounts"] = [{"name": "c", "config_dir": "", "linux_user": "svc"}]
        got = resolve_accounts(Settings.model_validate(data))
        assert got.broken == () and len(got.accounts) == 1

    def test_supervisor_start_refuses_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from typer.testing import CliRunner

        from claude_task_runner.cli import app

        monkeypatch.setattr(linux_user_mod, "current_username", lambda: "agyuser")
        queue = tmp_path / "q"
        queue.mkdir()
        (tmp_path / "agyhome").mkdir()
        (queue / "claude_runner.toml").write_text(
            f'[backends.agy]\nenabled = true\nstate_dir = "{tmp_path / "state"}"\n\n'
            f'[[accounts]]\nname = "ag"\nbackend = "agy"\nconfig_dir = "{tmp_path / "agyhome"}"\n'
            'linux_user = "agyuser"\n',
            encoding="utf-8",
        )
        with patch(
            "claude_task_runner.cli.supervisor_cmd.start_daemon",
            side_effect=AssertionError("start_daemon reached"),
        ):
            result = CliRunner().invoke(app, ["supervisor", "start", "--queue", str(queue)])
        assert result.exit_code == 78, result.output
        assert "ag.3p: the agy backend runs its workers as their own Linux user" in result.stdout


class TestTheQueuePermissionCheckLeavesAgyOut:
    """It tells an operator to put each linux_user in the queue's group and to chmod -R g+rwX
    the queue directory. For an agy user that would hand the worker the queue's files, the
    queue's claude_runner.toml among them, which is the opposite of what keeps the guard
    out of its reach."""

    def test_an_agy_only_queue_is_skipped_not_told_to_open_the_queue(self, tmp_path: Path) -> None:
        from claude_task_runner.doctor.checks import check_queue_perms_for_linux_users

        queue = tmp_path / "q"
        queue.mkdir(mode=0o755)
        got = check_queue_perms_for_linux_users(_settings(tmp_path), queue)
        assert got.status is CheckStatus.PASS
        assert "no account shares the queue directory" in got.detail
        assert got.remediation == ""

    def test_a_claude_user_beside_it_is_still_checked_and_only_it_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.doctor.checks import check_queue_perms_for_linux_users

        data = load_defaults()
        data["usage"] = {**data["usage"], "source": "api"}
        data["backends"] = _settings(tmp_path).backends
        data["accounts"] = [
            {"name": "c", "config_dir": "", "linux_user": "claudeworker"},
            {
                "name": "ag",
                "backend": "agy",
                "config_dir": str(tmp_path / "agyhome"),
                "linux_user": "agyuser",
            },
        ]
        queue = tmp_path / "q"
        queue.mkdir(mode=0o755)
        got = check_queue_perms_for_linux_users(Settings.model_validate(data), queue)
        text = got.detail + got.remediation
        assert "claudeworker" in text
        assert "agyuser" not in text


class TestTheUserMustReachItsRoots:
    """The hook is read from the root, so every directory on the way must be entered."""

    @pytest.fixture
    def built(self, tmp_path: Path) -> tuple[Settings, Path, Path]:
        state = tmp_path / "state"
        accounts = state / "ag.3p"
        root = accounts / "root-abc"
        root.mkdir(parents=True)
        (tmp_path / "repo").mkdir()
        settings = _settings(tmp_path)
        table = dict(settings.backends["agy"])
        table["operator_repos"] = [str(tmp_path / "repo")]
        creds = tmp_path / "creds"
        creds.write_text("{}")
        table["unreadable_paths"] = [str(creds)]
        return settings.model_copy(update={"backends": {"agy": table}}), accounts, root

    @staticmethod
    def _asker(state: Path, no: set[tuple[str, str]]) -> _Asked:
        return _Asked(
            {pair: False for pair in no},
            reach=lambda path: (
                path.startswith(str(state)) or str(state).startswith(path.rstrip("/"))
            ),
        )

    def test_every_account_directory_and_root_is_asked_about_for_read_and_enter(
        self, tmp_path: Path, built: tuple[Settings, Path, Path]
    ) -> None:
        settings, accounts, root = built
        ask = self._asker(tmp_path / "state", set())
        got = check_agy_isolation(settings, run=ask)
        assert got.status is CheckStatus.PASS, got.remediation
        for path in (tmp_path / "state", accounts, root):
            assert ("-r", str(path)) in set(ask.asked), path
            assert ("-x", str(path)) in set(ask.asked), path
        for parent in (tmp_path / "state").parents:
            assert ("-x", str(parent)) in set(ask.asked), parent

    @pytest.mark.parametrize("which", ["accounts", "root"])
    def test_an_account_directory_or_root_it_cannot_enter_is_a_fail(
        self, tmp_path: Path, built: tuple[Settings, Path, Path], which: str
    ) -> None:
        """A directory made under a restrictive umask: ``agy`` would find no hook there."""
        settings, accounts, root = built
        shut = accounts if which == "accounts" else root
        got = check_agy_isolation(
            settings, run=self._asker(tmp_path / "state", {("-x", str(shut))})
        )
        assert got.status is CheckStatus.FAIL
        assert f"agyuser cannot enter {shut}, which leads to its hook roots" in got.remediation

    def test_a_parent_it_cannot_enter_is_a_fail(
        self, tmp_path: Path, built: tuple[Settings, Path, Path]
    ) -> None:
        settings, _, _ = built
        got = check_agy_isolation(
            settings, run=self._asker(tmp_path / "state", {("-x", str(tmp_path))})
        )
        assert got.status is CheckStatus.FAIL
        assert f"cannot enter {tmp_path}," in got.remediation


class TestTheBinaryCheckSeparatesNoFromCannotAsk:
    @pytest.fixture(autouse=True)
    def agy_on_the_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/local/bin/{name}")

    def _result(self, tmp_path: Path, reply: subprocess.CompletedProcess[str] | Exception) -> Any:
        def run(cmd: list[str], **kwargs: Any) -> Any:
            if isinstance(reply, Exception):
                raise reply
            return reply

        with patch("claude_task_runner.as_user.subprocess.run", run):
            return check_agy_binary(_settings(tmp_path))

    def test_a_yes_passes(self, tmp_path: Path) -> None:
        got = self._result(tmp_path, subprocess.CompletedProcess([], 0, "yes\n", ""))
        assert got.status is CheckStatus.PASS

    def test_a_no_is_cannot_execute(self, tmp_path: Path) -> None:
        got = self._result(tmp_path, subprocess.CompletedProcess([], 0, "no\n", ""))
        assert got.status is CheckStatus.FAIL
        assert "agyuser cannot execute /usr/local/bin/agy" in got.detail

    @pytest.mark.parametrize(
        "reply",
        [
            subprocess.CompletedProcess([], 1, "", "sudo: a password is required\n"),
            subprocess.CompletedProcess([], 0, "maybe\n", ""),
            subprocess.TimeoutExpired("sudo", 15),
            OSError("no sudo"),
        ],
        ids=["sudo-refused", "no-answer", "timeout", "oserror"],
    )
    def test_a_sudo_that_refused_is_not_a_pass_and_not_a_no(
        self, tmp_path: Path, reply: Any
    ) -> None:
        got = self._result(tmp_path, reply)
        assert got.status is CheckStatus.FAIL
        assert "could not ask whether agyuser can execute" in got.detail


class TestTheHooksPythonRunsTheGuard:
    def test_the_interpreter_that_runs_it_is_fine(self) -> None:
        assert _python_problem(sys.executable) is None

    def test_an_interpreter_that_is_not_there(self) -> None:
        assert "FileNotFoundError" in (_python_problem("/nonexistent/python3") or "")

    def test_one_that_cannot_import_what_the_guard_needs_is_found_by_its_silence(self) -> None:
        got = _python_problem(
            sys.executable,
            lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", "ImportError: no signal\n"),
        )
        assert got is not None and "ImportError" in got

    def test_one_that_exits_0_without_running_the_guard_is_not_believed(self) -> None:
        got = _python_problem(
            "/bin/true", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "", "")
        )
        assert got is not None and "no output" in got

    def test_the_check_fails_naming_it_with_the_way_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(tmp_path)
        table = {**settings.backends["agy"], "guard_python": "/nonexistent/python3"}
        settings = settings.model_copy(update={"backends": {"agy": table}})
        got = check_agy_guard(settings)
        assert got.status is CheckStatus.FAIL
        assert "/nonexistent/python3 cannot run the guard" in got.detail
        assert "guard_python" in got.remediation


class TestTheModelsCheckShowsBothStreams:
    def test_a_failure_shows_stdout_when_stderr_holds_only_a_blank(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/local/bin/{name}")
        done = subprocess.CompletedProcess([], 1, "Please sign in\n", "\n")
        with patch("claude_task_runner.backends.agy.doctor.subprocess.run", lambda *a, **k: done):
            got = check_agy_models(_settings(tmp_path))
        assert got.status is CheckStatus.WARN
        assert "Please sign in" in got.detail


class TestOneSudoBuilderAndOneProbe:
    """No second wrapper, and no quiet fall back to a bare ``sudo`` that is not on the PATH."""

    @pytest.fixture
    def no_sudo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            shutil,
            "which",
            lambda name, *a, **k: None if name == "sudo" else f"/usr/local/bin/{name}",
        )

    def test_the_module_is_gone(self) -> None:
        import importlib.util

        assert importlib.util.find_spec("claude_task_runner.backends.agy.probe") is None

    def test_with_no_sudo_the_binary_check_could_not_ask_and_fails(
        self, tmp_path: Path, no_sudo: None
    ) -> None:
        got = check_agy_binary(_settings(tmp_path))
        assert got.status is CheckStatus.FAIL
        assert "could not ask whether agyuser can execute" in got.detail

    def test_with_no_sudo_a_session_is_not_found_and_nothing_is_run(
        self, tmp_path: Path, no_sudo: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def never(*a: Any, **k: Any) -> Any:
            raise AssertionError("a command was run")

        monkeypatch.setattr(subprocess, "run", never)
        assert AgyBackend().session_exists("sess-1", str(tmp_path), "agyuser") is False

    def test_with_no_sudo_the_models_check_says_so(
        self, tmp_path: Path, no_sudo: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def never(*a: Any, **k: Any) -> Any:
            raise AssertionError("a command was run")

        monkeypatch.setattr(subprocess, "run", never)
        got = check_agy_models(_settings(tmp_path))
        assert got.status is CheckStatus.WARN
        assert "sudo not on PATH" in got.detail

    def test_with_no_sudo_the_isolation_check_fails_on_its_canary(
        self, tmp_path: Path, no_sudo: None
    ) -> None:
        got = check_agy_isolation(_settings(tmp_path))
        assert got.status is CheckStatus.FAIL
        assert "sudo not on PATH" in got.remediation

    def test_the_doctor_and_the_backend_run_the_resolved_executable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "shutil.which", lambda name, *a, **k: f"/opt/agy/bin/{name}" if name == "agy" else None
        )
        monkeypatch.setattr(
            AgySettings, "resolved_executable", lambda self: "/opt/agy/bin/agy", raising=True
        )
        from claude_task_runner.backends.agy.doctor import _what_runs

        assert ("the agy binary", "/opt/agy/bin/agy") in _what_runs(AgySettings())
