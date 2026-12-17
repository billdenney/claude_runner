"""The supervisor's git calls on a workspace that the worker's own user owns (ADR-0045 §8).

A clone the worker's Linux user owns has a ``.git/config`` that user writes, and git runs
the commands that config names (``core.fsmonitor``, a hook). The supervisor's calls on it
(the HEAD snapshot, the commit, dirty and unpushed checks of the output-evidence gate)
therefore run as that user, with ``HOME`` and nothing else of the supervisor's
environment, and never with the clone as the supervisor's working directory. A failure to
run them is an error, not an empty answer.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from claude_task_runner import as_user as as_user_mod
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import (
    WORKSPACE_GIT_STOP_REASON,
    _new_commit_since,
    _snapshot_pre_dispatch_sha,
    _uncommitted_paths,
    _unpushed_commits,
    _verify_output_evidence,
)
from claude_task_runner.runner.git_as import WorkspaceGitError, run_git

from ._fake_backend import RecordingBackend
from .test_dispatch_unstartable import (
    UNSTARTABLE_STOP_REASON,
    _dispatch,
    _FakePopen,
)

USER = "agyuser"
WORKSPACE = Path("/home/agyuser/work/t1")


class SeparateUserBackend(RecordingBackend):
    """A backend whose worker owns its workspace."""

    name: ClassVar[str] = "separate"
    requires_linux_user: ClassVar[bool] = True


class FakeRun:
    """``subprocess.run`` answering from a script and recording every call."""

    def __init__(self, *answers: tuple[int, str, str] | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        rc, out, err = answer
        return subprocess.CompletedProcess(argv, rc, out, err)


@pytest.fixture(autouse=True)
def _user_and_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatcher_mod, "user_home", lambda user: Path(f"/home/{user}"))
    monkeypatch.setattr(as_user_mod, "user_home", lambda user: Path(f"/home/{user}"))
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("GITLAB_PAT", "the-supervisors-secret")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    (qd / "todo").mkdir(parents=True)
    (qd / ".claude_task_runner" / "state").mkdir(parents=True)
    return qd


def _run(fake: FakeRun) -> Any:
    return patch.object(dispatcher_mod.subprocess, "run", fake)


class TestTheCommand:
    def test_git_runs_as_the_user_with_home_only_from_the_root_directory(self) -> None:
        fake = FakeRun((0, "abc123\n", ""))
        with _run(fake):
            done = run_git(WORKSPACE, ["rev-parse", "HEAD"], timeout=5, git_user=USER)
        assert done.stdout == "abc123\n"
        [(argv, kwargs)] = fake.calls
        assert argv == [
            "/usr/bin/sudo",
            "-n",
            "-u",
            USER,
            "env",
            f"HOME=/home/{USER}",
            "git",
            "-C",
            str(WORKSPACE),
            "rev-parse",
            "HEAD",
        ]
        # The supervisor's working directory is not the clone, and the only variable of
        # the supervisor's that reaches sudo is PATH.
        assert kwargs["cwd"] == "/"
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin"}
        assert "the-supervisors-secret" not in " ".join(argv)

    def test_without_a_user_git_runs_in_the_directory_as_the_supervisor(self) -> None:
        fake = FakeRun((0, "", ""))
        with _run(fake):
            run_git(WORKSPACE, ["status"], timeout=5, git_user=None)
        [(argv, kwargs)] = fake.calls
        assert argv == ["git", "status"]
        assert kwargs["cwd"] == str(WORKSPACE)
        assert "env" not in kwargs

    def test_with_no_ok_codes_every_exit_status_comes_back(self) -> None:
        """A caller that judges git's answer itself (the worktree reclaim) gets it."""
        fake = FakeRun((1, "", "not an ancestor"))
        with _run(fake):
            done = run_git(WORKSPACE, ["merge-base"], timeout=5, git_user=USER, ok_codes=None)
        assert (done.returncode, done.stderr) == (1, "not an ancestor")

    def test_with_no_ok_codes_a_git_that_cannot_run_is_still_an_error(self) -> None:
        with (
            _run(FakeRun(subprocess.TimeoutExpired("sudo", 5))),
            pytest.raises(WorkspaceGitError, match="could not run"),
        ):
            run_git(WORKSPACE, ["status"], timeout=5, git_user=USER, ok_codes=None)


class TestEveryCallRunsAsTheUser:
    """No helper reaches the operator-side branch when it is given a user."""

    CALLS: ClassVar[list[tuple[str, Any, tuple[int, str, str]]]] = [
        (
            "snapshot",
            lambda: _snapshot_pre_dispatch_sha(WORKSPACE, git_user=USER),
            (0, "abc\n", ""),
        ),
        ("commit", lambda: _new_commit_since(WORKSPACE, "abc", git_user=USER), (0, "1\n", "")),
        ("dirty", lambda: _uncommitted_paths(WORKSPACE, git_user=USER), (0, "", "")),
        ("unpushed", lambda: _unpushed_commits(WORKSPACE, git_user=USER), (0, "", "")),
    ]

    @pytest.mark.parametrize(("name", "call", "answer"), CALLS, ids=[c[0] for c in CALLS])
    def test_the_call_goes_through_sudo_and_never_runs_in_the_clone(
        self, name: str, call: Any, answer: tuple[int, str, str]
    ) -> None:
        fake = FakeRun(answer)
        with _run(fake):
            call()
        assert fake.calls, name
        for argv, kwargs in fake.calls:
            assert argv[:5] == ["/usr/bin/sudo", "-n", "-u", USER, "env"], argv
            assert kwargs["cwd"] == "/"

    @pytest.mark.parametrize(("name", "call", "answer"), CALLS, ids=[c[0] for c in CALLS])
    def test_a_failure_is_an_error_not_an_empty_answer(
        self, name: str, call: Any, answer: tuple[int, str, str]
    ) -> None:
        # Not [] (nothing changed), not None (no HEAD), not False (no new commit).
        for failure in (
            (128, "", "fatal: detected dubious ownership"),
            (1, "", "sudo: a password is required"),
        ):
            if name == "snapshot" and failure[0] == 1 and "sudo" not in failure[2]:
                continue
            with _run(FakeRun(failure)), pytest.raises(WorkspaceGitError):
                call()

    @pytest.mark.parametrize(("name", "call", "answer"), CALLS, ids=[c[0] for c in CALLS])
    def test_a_command_that_cannot_start_or_is_too_slow_is_an_error(
        self, name: str, call: Any, answer: tuple[int, str, str]
    ) -> None:
        for exc in (
            OSError("no such file"),
            subprocess.TimeoutExpired(["sudo"], 5),
        ):
            with _run(FakeRun(exc)), pytest.raises(WorkspaceGitError):
                call()

    @pytest.mark.parametrize(("name", "call", "answer"), CALLS, ids=[c[0] for c in CALLS])
    def test_missing_sudo_is_an_error(
        self, name: str, call: Any, answer: tuple[int, str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: None)
        with _run(FakeRun(answer)), pytest.raises(WorkspaceGitError, match="sudo not on PATH"):
            call()

    def test_an_unknown_user_is_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from claude_task_runner.config.paths import ConfigDirError

        def gone(user: str) -> Path:
            raise ConfigDirError(f"no such user {user}")

        monkeypatch.setattr(as_user_mod, "user_home", gone)
        with _run(FakeRun((0, "", ""))), pytest.raises(WorkspaceGitError, match="no such user"):
            _uncommitted_paths(WORKSPACE, git_user=USER)


class TestWhatTheyAnswer:
    def test_the_head_of_a_repository_is_read(self) -> None:
        with _run(FakeRun((0, "abc123\n", ""))):
            assert _snapshot_pre_dispatch_sha(WORKSPACE, git_user=USER) == "abc123"

    def test_a_repository_with_no_commit_has_no_head_and_is_not_an_error(self) -> None:
        # ``rev-parse --verify --quiet`` is silent and exits 1 for a missing revision;
        # sudo's own refusals say something on stderr, and are errors.
        with _run(FakeRun((1, "", ""))):
            assert _snapshot_pre_dispatch_sha(WORKSPACE, git_user=USER) is None
        with (
            _run(FakeRun((1, "", "sudo: a password is required\n"))),
            pytest.raises(WorkspaceGitError, match="password"),
        ):
            _snapshot_pre_dispatch_sha(WORKSPACE, git_user=USER)

    def test_a_commit_since_the_snapshot_is_counted(self) -> None:
        with _run(FakeRun((0, "2\n", ""))):
            assert _new_commit_since(WORKSPACE, "abc", git_user=USER) is True
        with _run(FakeRun((0, "0\n", ""))):
            assert _new_commit_since(WORKSPACE, "abc", git_user=USER) is False

    def test_dirty_paths_are_listed(self) -> None:
        with _run(FakeRun((0, " M a.R\n?? b.R\n", ""))):
            assert _uncommitted_paths(WORKSPACE, git_user=USER) == ["a.R", "b.R"]

    def test_no_remote_ref_means_nothing_can_be_unpushed(self) -> None:
        # for-each-ref succeeds and prints nothing: a legitimate empty answer.
        fake = FakeRun((0, "", ""))
        with _run(fake):
            assert _unpushed_commits(WORKSPACE, git_user=USER) == []
        assert len(fake.calls) == 1

    def test_unpushed_commits_are_listed(self) -> None:
        fake = FakeRun((0, "refs/remotes/origin/main\n", ""), (0, "def456 work\n", ""))
        with _run(fake):
            assert _unpushed_commits(WORKSPACE, git_user=USER) == ["def456 work"]


def _task(tmp_path: Path) -> Task:
    return Task(id="t1", title="t", prompt="p", working_dir=tmp_path)


class TestTheEvidenceGate:
    def test_a_workspace_that_cannot_be_inspected_fails_the_run(self, tmp_path: Path) -> None:
        run = dispatcher_mod.RunRecord(
            attempt=1,
            started_at=_now(),
            finished_at=_now(),
            stop_reason="end_turn",
            duration_s=1.0,
            account="ag",
        )
        prior = TaskState(task_id="t1", status="running", attempts=1)
        with _run(FakeRun((128, "", "fatal: detected dubious ownership"))):
            state, record = dispatcher_mod._finalize_state(
                prior=prior,
                plan=dispatcher_mod.SpawnPlan(dispatcher_mod.ResumeStrategy.FRESH, None, "p", []),
                task=_task(tmp_path),
                run=run,
                summary=dispatcher_mod.StreamSummary(),
                cap_violation=None,
                pre_sha="abc",
                has_open_sidecar=False,
                git_user=USER,
            )
        assert state.status == "failed"
        assert record.stop_reason == WORKSPACE_GIT_STOP_REASON
        assert record.error is not None and "dubious ownership" in record.error

    def test_the_gate_asks_git_as_the_user_for_each_of_its_questions(self, tmp_path: Path) -> None:
        fake = FakeRun((0, "", ""))
        with _run(fake):
            evidence = _verify_output_evidence(
                task=_task(tmp_path), pre_sha="abc", has_open_sidecar=True, git_user=USER
            )
        assert evidence.has_sidecar is True
        assert len(fake.calls) == 3  # commit count, status, remote refs
        assert all(argv[:5] == ["/usr/bin/sudo", "-n", "-u", USER, "env"] for argv, _ in fake.calls)


def _now() -> Any:
    from datetime import UTC, datetime

    return datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


class TestWhoseUser:
    def test_a_backend_that_owns_its_workspace_is_judged_as_its_user(self) -> None:
        assert dispatcher_mod._git_user(SeparateUserBackend(), USER) == USER

    def test_any_other_backend_is_judged_as_the_supervisor(self) -> None:
        assert dispatcher_mod._git_user(ClaudeBackend(), USER) is None
        assert dispatcher_mod._git_user(ClaudeBackend(), None) is None

    def test_a_separate_user_backend_without_a_user_is_refused(self) -> None:
        with pytest.raises(dispatcher_mod.DispatchError, match="no linux_user is known"):
            dispatcher_mod._git_user(SeparateUserBackend(), None)


class TestARealRepositoryWhoseConfigRunsACommand:
    """``core.fsmonitor`` is a command git runs on ``status``. In a clone the worker's user
    owns it is the user's to set, so the supervisor must not run ``status`` there itself."""

    @staticmethod
    def _repo(tmp_path: Path) -> tuple[Path, Path]:
        repo = tmp_path / "clone"
        repo.mkdir()
        marker = tmp_path / "ran-as"
        hook = tmp_path / "fsmonitor.sh"
        hook.write_text(f'#!/bin/sh\necho "$(id -un) in $PWD" >> {marker}\nexit 0\n')
        hook.chmod(0o755)
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.org"],
            ["config", "user.name", "t"],
            ["config", "core.fsmonitor", str(hook)],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        (repo / "stray.txt").write_text("x")
        return repo, marker

    def test_status_runs_through_sudo_from_the_root_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, marker = self._repo(tmp_path)
        log = tmp_path / "sudo-calls"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        sudo = fake_bin / "sudo"
        # Stands in for sudo: records where it was started, drops "-n -u <user>", and runs
        # the rest (``env HOME=... git -C <repo> status ...``).
        sudo.write_text(f'#!/bin/sh\necho "$PWD" >> {log}\nshift 3\nexec "$@"\n')
        sudo.chmod(0o755)
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: str(sudo))
        monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
        monkeypatch.setattr(dispatcher_mod, "user_home", lambda user: tmp_path)

        assert _uncommitted_paths(repo, git_user=USER) == ["stray.txt"]

        assert log.read_text().splitlines() == ["/"]  # never started in the clone
        # git itself ran the configured command, in the clone, as the process sudo started.
        assert marker.read_text().strip().endswith(f"in {repo}")

    def test_a_status_the_supervisor_runs_itself_does_run_the_command(self, tmp_path: Path) -> None:
        # What the as-user path exists to avoid: here the command runs as the supervisor.
        repo, marker = self._repo(tmp_path)
        assert _uncommitted_paths(repo) == ["stray.txt"]
        assert marker.exists()


class TestADispatchWhoseWorkspaceCannotBeRead:
    def test_the_task_is_deferred_and_no_worker_starts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queue_dir: Path, home: Path
    ) -> None:
        config_dir = tmp_path / "agyhome"
        config_dir.mkdir()
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "alice")
        task = Task(id="t1", title="T", prompt="p", working_dir=tmp_path)
        _FakePopen.started.clear()
        with (
            _run(FakeRun((1, "", "sudo: a password is required\n"))),
            patch("subprocess.Popen", _FakePopen),
        ):
            outcome = _dispatch(
                queue_dir,
                task,
                claude_config_dir=str(config_dir),
                linux_user=USER,
                backend=SeparateUserBackend(),
            )
        assert outcome.new_state.status == "deferred"
        assert outcome.run_record.stop_reason == UNSTARTABLE_STOP_REASON
        assert outcome.new_state.deferred_reason is not None
        assert "git rev-parse as 'agyuser'" in outcome.new_state.deferred_reason
        assert "a password is required" in outcome.new_state.deferred_reason
        assert _FakePopen.started == []
        assert outcome.new_state.attempts == 2  # not counted: the prior state's two


class TestTheHelperIsOneOthersCanImport:
    def test_it_lives_in_its_own_module_and_the_dispatcher_keeps_no_copy(self) -> None:
        """``worktree/reclaim.py`` runs git on a worker-owned workspace as well, and reuses
        this rather than grow a second."""
        from claude_task_runner.runner import git_as

        assert dispatcher_mod.WorkspaceGitError is git_as.WorkspaceGitError
        assert dispatcher_mod.run_git is git_as.run_git
        assert not hasattr(dispatcher_mod, "_git")
