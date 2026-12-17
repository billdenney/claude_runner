"""The agent's push with real git against a local bare remote (ADR-0048 section 6).

The worker's commands run as this test's user (the sudo prefix is taken off); the
agent's run as they do in production. Covered: the bundle the worker writes, the
checked fetch into the agent's mirror, the ancestry check against the attempt's start,
the push itself, and a push the remote rejects because the branch has moved on past
the commit, as it does when an agent pushes again after going down before it recorded
its first push.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.agent.config import PushSettings
from claude_task_runner.agent.push import PushOutcome, push_workspace

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No user or system git configuration, and a fixed identity for commits."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name, value in _IDENTITY.items():
        monkeypatch.setenv(name, value)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _commit(clone: Path, name: str) -> str:
    (clone / name).write_text(name + "\n")
    _git(clone, "add", name)
    _git(clone, "commit", "--quiet", "-m", name)
    return _git(clone, "rev-parse", "HEAD")


def _as_this_user(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    """Run a worker command with its sudo and env prefix taken off."""
    command = list(argv)
    if "-u" in command:
        command = command[command.index("-u") + 2 :]
        if command and command[0] == "env":
            command = command[1:]
            while command and "=" in command[0]:
                command = command[1:]
    assert command[0] == "git", command
    return subprocess.run(
        command, capture_output=True, text=True, timeout=kw.get("timeout"), check=False
    )


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.remote = tmp_path / "remote.git"
        _git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(self.remote))
        self.clone = tmp_path / "work" / "t1"
        self.clone.parent.mkdir()
        _git(tmp_path, "clone", "--quiet", str(self.remote), str(self.clone))
        self.start = _commit(self.clone, "base")
        _git(self.clone, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        _git(self.clone, "checkout", "--quiet", "-b", "claude/t1")
        self.run_dir = tmp_path / "run"
        self.run_dir.mkdir()
        self.mirrors = tmp_path / "mirrors"

    def remote_head(self, branch: str = "claude/t1") -> str:
        return _git(self.remote, "rev-parse", f"refs/heads/{branch}")

    def push(self, *, start_sha: str | None = None) -> PushOutcome:
        bundle = self.run_dir / "push.bundle"
        bundle.unlink(missing_ok=True)
        return push_workspace(
            worker_user=pwd.getpwuid(os.getuid()).pw_name,
            cwd=str(self.clone),
            run_dir=self.run_dir,
            mirrors_dir=self.mirrors,
            settings=PushSettings(remotes=[str(self.remote)]),
            task_id="t1",
            start_sha=self.start if start_sha is None else start_sha,
            time_left=lambda: 120.0,
            worker_uid=os.getuid(),
            run_worker=_as_this_user,
        )

    def mirror_refs(self) -> list[str]:
        (mirror,) = self.mirrors.glob("*.git")
        return _git(mirror, "for-each-ref", "--format=%(refname)").split()


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_a_commit_is_pushed_through_the_bundle_and_the_mirror(repo: Repo) -> None:
    head = _commit(repo.clone, "work")
    outcome = repo.push()
    assert (outcome.status, outcome.branch, outcome.commit) == ("pushed", "claude/t1", head)
    assert repo.remote_head() == head
    assert repo.mirror_refs() == [], "the mirror keeps no ref of the task"


def test_a_rejected_push_of_a_commit_already_on_the_branch_is_pushed(
    repo: Repo, tmp_path: Path
) -> None:
    """The agent pushed, went down before recording it, and the branch moved on: the
    push it makes again is rejected, and the commit is on the remote all the same."""
    head = _commit(repo.clone, "work")
    assert repo.push().status == "pushed"
    other = tmp_path / "other"
    _git(tmp_path, "clone", "--quiet", "-b", "claude/t1", str(repo.remote), str(other))
    later = _commit(other, "later")
    _git(other, "push", "--quiet", "origin", "claude/t1")

    outcome = repo.push()
    assert (outcome.status, outcome.commit) == ("pushed", head), outcome.detail
    assert repo.remote_head() == later, "nothing was forced"
    assert repo.mirror_refs() == []


def test_a_rejected_push_of_a_commit_not_on_the_branch_fails(repo: Repo, tmp_path: Path) -> None:
    other = tmp_path / "other"
    _git(tmp_path, "clone", "--quiet", str(repo.remote), str(other))
    _git(other, "checkout", "--quiet", "-b", "claude/t1")
    theirs = _commit(other, "theirs")
    _git(other, "push", "--quiet", "origin", "claude/t1")
    _commit(repo.clone, "mine")

    outcome = repo.push()
    assert outcome.status == "failed"
    assert "push" in outcome.detail
    assert repo.remote_head() == theirs


def test_a_commit_that_does_not_descend_from_the_start_is_not_pushed(repo: Repo) -> None:
    _git(repo.clone, "checkout", "--quiet", "--orphan", "claude/t1-orphan")
    _commit(repo.clone, "unrelated")
    _git(repo.clone, "branch", "--quiet", "-M", "claude/t1")
    outcome = repo.push()
    assert outcome.status == "failed"
    assert "does not descend from the attempt's start" in outcome.detail
    assert repo.mirror_refs() == []
