"""Regression tests for per-task on-disk TMPDIR/TMP/TEMP on cross-user worker pools.

On hosts where ``/tmp`` is a small tmpfs with a fixed inode limit, workers running R /
rxode2 builds as another Linux user (``agy-worker``, etc.) exhaust ``/tmp`` inodes and
break every session on the host. These tests pin that:

* ``agy`` pools (``agy.gemini``, ``agy.3p``) and any other pool launched as a different
  Linux user carry ``TMPDIR``, ``TMP`` and ``TEMP`` pointing to a per-task disk directory
  under the worker's own work root (or home), never under ``/tmp``;
* the directory is created before the worker starts and removed after it exits (including
  on spawn failure, post-restart adoption/finalization, and agent-leased runs).
"""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from claude_task_runner.as_user import AsUserError
from claude_task_runner.backends.agy import AgyBackend
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.config.loader import load_settings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.runner.worker_tmpdir import (
    TMP_DIR_NAME,
    TMP_ENV_NAMES,
    create_worker_tmpdir,
    is_under_tmp,
    remove_worker_tmpdir,
    worker_tmpdir_path,
)


class _FrozenClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 100.0


def _env_map_from_sudo_prefix(prefix: list[str]) -> dict[str, str]:
    """Extract ``KEY=VALUE`` pairs following ``env`` in a ``sudo`` prefix."""
    idx = prefix.index("env")
    pairs: dict[str, str] = {}
    for token in prefix[idx + 1 :]:
        if "=" not in token:
            break
        key, value = token.split("=", 1)
        pairs[key] = value
    return pairs


def _make_task(task_id: str = "maint-agy-worker-tmpdir", working_dir: Path | None = None) -> Task:
    return Task(
        id=task_id,
        title="Test task",
        prompt="Do work",
        working_dir=working_dir,
        model="gemini-4-neon",
        effort="medium",
        needs_capabilities=[],
    )


def _default_settings_kwargs() -> dict[str, Any]:
    s = load_settings()
    return {
        "backend": ClaudeBackend(),
        "backend_settings": s,
        "settings_caps": s.task_caps,
        "settings_hooks": s.hooks,
        "settings_failure_classifier": s.failure_classifier,
        "settings_dispatch": s.dispatch,
    }


def _plan() -> SpawnPlan:
    return SpawnPlan(ResumeStrategy.FRESH, None, "Do work", [])


class TestWorkerTmpdirPath:
    def test_agy_work_root_places_tmpdir_under_work_root_not_tmp(self) -> None:
        tmpdir = worker_tmpdir_path(
            "oasweep_PMC12345",
            working_dir=Path("/srv/agy-work/oasweep_PMC12345"),
            worker_home="/home/agy-worker",
            linux_user="agy-worker",
        )
        assert tmpdir.parent == Path("/srv/agy-work") / TMP_DIR_NAME
        assert not is_under_tmp(tmpdir)
        # Sibling to the git workspace, never inside it.
        assert Path("/srv/agy-work/oasweep_PMC12345") not in tmpdir.parents

    def test_working_dir_under_tmp_falls_back_to_worker_home_outside_tmp(self) -> None:
        tmpdir = worker_tmpdir_path(
            "task-1",
            working_dir=Path("/tmp/some-work/task-1"),
            worker_home="/home/agy-worker",
            linux_user="agy-worker",
        )
        assert tmpdir == Path("/home/agy-worker") / TMP_DIR_NAME / "task-1"
        assert not is_under_tmp(tmpdir)

    def test_no_working_dir_uses_worker_home(self) -> None:
        tmpdir = worker_tmpdir_path(
            "task-2",
            working_dir=None,
            worker_home="/home/bill-work",
            linux_user="bill-work",
        )
        assert tmpdir == Path("/home/bill-work") / TMP_DIR_NAME / "task-2"
        assert not is_under_tmp(tmpdir)

    def test_operator_owned_work_root_falls_back_to_worker_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        operator_root = tmp_path / "operator-worktrees"
        operator_root.mkdir()
        # Pretend the worker user has a different uid than the owner of operator_root.
        fake_pw = type("Pw", (), {"pw_uid": operator_root.stat().st_uid + 9999})()
        monkeypatch.setattr("pwd.getpwnam", lambda _u: fake_pw)

        tmpdir = worker_tmpdir_path(
            "task-3",
            working_dir=operator_root / "task-3",
            worker_home="/home/other-worker",
            linux_user="other-worker",
        )
        assert tmpdir == Path("/home/other-worker") / TMP_DIR_NAME / "task-3"
        assert not is_under_tmp(tmpdir)


class TestLaunchEnvironmentOutsideTmp:
    """Both agy pools (agy.gemini / agy.3p) and any other cross-user pool carry
    TMPDIR, TMP and TEMP pointing outside /tmp."""

    @pytest.mark.parametrize("pool_name", ["agy.gemini", "agy.3p"])
    def test_agy_pools_launch_with_tmpdir_under_work_root_outside_tmp(
        self, pool_name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "bill")
        monkeypatch.setattr(
            AgyBackend, "account_env", lambda _self, _cfg: {"HOME": "/home/agy-worker"}
        )

        workspace = Path(f"/srv/agy-work/task-{pool_name}")
        env, prefix, stdin = dispatcher_mod._account_spawn(
            AgyBackend(),
            "/home/agy-worker",
            "agy-worker",
            f"task-{pool_name}",
            working_dir=workspace,
        )
        assert env is None
        assert stdin is None
        pairs = _env_map_from_sudo_prefix(prefix)
        for var in TMP_ENV_NAMES:
            assert var in pairs, f"{pool_name} missing {var} in sudo launch env"
            target = Path(pairs[var])
            assert not is_under_tmp(target), f"{var}={target} must not be under /tmp"
            assert target.parent == Path("/srv/agy-work") / TMP_DIR_NAME
        assert pairs["TMPDIR"] == pairs["TMP"] == pairs["TEMP"]

    def test_other_cross_user_pool_launches_with_tmpdir_outside_tmp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "bill")
        monkeypatch.setattr(dispatcher_mod, "user_home", lambda _u: Path("/home/claude-worker"))
        monkeypatch.setattr(
            ClaudeBackend,
            "account_env",
            lambda _self, _cfg: {"CLAUDE_CONFIG_DIR": "/home/claude-worker/.claude"},
        )

        workspace = Path("/srv/claude-work/task-99")
        env, prefix, _stdin = dispatcher_mod._account_spawn(
            ClaudeBackend(),
            "/home/claude-worker/.claude",
            "claude-worker",
            "task-99",
            working_dir=workspace,
        )
        assert env is None
        pairs = _env_map_from_sudo_prefix(prefix)
        for var in TMP_ENV_NAMES:
            assert var in pairs
            target = Path(pairs[var])
            assert not is_under_tmp(target)
            assert target.parent == Path("/srv/claude-work") / TMP_DIR_NAME
        assert pairs["TMPDIR"] == pairs["TMP"] == pairs["TEMP"]

    def test_agent_lease_env_carries_tmpdir_outside_tmp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            AgyBackend, "account_env", lambda _self, _cfg: {"HOME": "/home/agy-worker"}
        )
        env, prefix, stdin = dispatcher_mod._agent_env(
            AgyBackend(),
            "/home/agy-worker",
            "task-lease-1",
            working_dir=Path("/srv/agy-work/task-lease-1"),
            linux_user="agy-worker",
        )
        assert prefix == []
        assert stdin is None
        for var in TMP_ENV_NAMES:
            assert var in env
            target = Path(env[var])
            assert not is_under_tmp(target)
            assert target.parent == Path("/srv/agy-work") / TMP_DIR_NAME
        assert env["TMPDIR"] == env["TMP"] == env["TEMP"]


class TestTmpdirLifecycle:
    """Per-task tmpdir is created before spawn and removed after exit (or spawn failure)."""

    def test_create_and_remove_helpers_run_as_linux_user(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        target = Path("/srv/agy-work/.ctr-tmp/t1")
        create_worker_tmpdir("agy-worker", target, run=fake_run)
        remove_worker_tmpdir("agy-worker", target, run=fake_run)

        assert calls[0] == [
            "/usr/bin/sudo",
            "-n",
            "-u",
            "agy-worker",
            "mkdir",
            "-p",
            "-m",
            "700",
            str(target),
        ]
        assert calls[1] == [
            "/usr/bin/sudo",
            "-n",
            "-u",
            "agy-worker",
            "rm",
            "-rf",
            "--",
            str(target),
        ]

    def test_dispatch_creates_before_popen_and_removes_after_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue_dir = tmp_path / "queue"
        (queue_dir / ".claude_task_runner" / "state").mkdir(parents=True)
        cfg_dir = tmp_path / "claude_other"
        cfg_dir.mkdir()
        work_root = tmp_path / "workroot"
        workspace = work_root / "t1"
        workspace.mkdir(parents=True)

        events: list[tuple[str, Any]] = []

        class _RecordingPopen:
            def __init__(self, argv: list[str], **_kwargs: Any) -> None:
                events.append(("popen", argv))
                self.pid = 4242
                self.returncode: int | None = 0
                result = json.dumps({"type": "result", "subtype": "success", "result": "ok"})
                self.stdout = io.StringIO(result + "\n")
                self.stderr = io.StringIO("")
                self.stdin = None

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        def fake_create(user: str, path: Path) -> None:
            events.append(("create", (user, path)))

        def fake_remove(user: str, path: Path) -> None:
            events.append(("remove", (user, path)))

        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "bill")
        monkeypatch.setattr(dispatcher_mod, "user_home", lambda _u: Path("/home/other-worker"))
        monkeypatch.setattr(dispatcher_mod, "create_worker_tmpdir", fake_create)
        monkeypatch.setattr(dispatcher_mod, "remove_worker_tmpdir", fake_remove)

        with (
            patch("claude_task_runner.runner.dispatcher.subprocess.Popen", _RecordingPopen),
            patch(
                "claude_task_runner.runner.dispatcher._snapshot_pre_dispatch_sha", return_value=None
            ),
            patch("claude_task_runner.claude_init.ensure_initialized"),
        ):
            dispatcher_mod.dispatch(
                task=_make_task("t1", working_dir=workspace),
                state=TaskState(task_id="t1"),
                plan=_plan(),
                queue_dir=queue_dir,
                clock=_FrozenClock(),
                claude_executable="claude",
                claude_config_dir=str(cfg_dir),
                linux_user="other-worker",
                account="work",
                persist_state=False,
                **_default_settings_kwargs(),
            )

        assert [kind for kind, _ in events] == ["create", "popen", "remove"]
        created_user, created_path = events[0][1]
        removed_user, removed_path = events[2][1]
        assert created_user == removed_user == "other-worker"
        assert created_path == removed_path
        pairs = _env_map_from_sudo_prefix(events[1][1])
        assert pairs["TMPDIR"] == str(created_path)
        assert pairs["TMP"] == str(created_path)
        assert pairs["TEMP"] == str(created_path)

    def test_dispatch_removes_tmpdir_when_popen_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue_dir = tmp_path / "queue"
        (queue_dir / ".claude_task_runner" / "state").mkdir(parents=True)
        cfg_dir = tmp_path / "claude_other"
        cfg_dir.mkdir()

        events: list[str] = []

        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "bill")
        monkeypatch.setattr(dispatcher_mod, "user_home", lambda _u: Path("/home/other-worker"))
        monkeypatch.setattr(
            dispatcher_mod, "create_worker_tmpdir", lambda _u, _p: events.append("create")
        )
        monkeypatch.setattr(
            dispatcher_mod, "remove_worker_tmpdir", lambda _u, _p: events.append("remove")
        )

        def boom(*_args: Any, **_kwargs: Any) -> Any:
            raise OSError("exec failed")

        with (
            patch("subprocess.Popen", side_effect=boom),
            patch("claude_task_runner.claude_init.ensure_initialized"),
        ):
            outcome = dispatcher_mod.dispatch(
                task=_make_task("t2"),
                state=TaskState(task_id="t2"),
                plan=_plan(),
                queue_dir=queue_dir,
                clock=_FrozenClock(),
                claude_executable="claude",
                claude_config_dir=str(cfg_dir),
                linux_user="other-worker",
                account="work",
                persist_state=False,
                **_default_settings_kwargs(),
            )

        assert events == ["create", "remove"]
        assert outcome.new_state.status == "deferred"

    def test_dispatch_defers_without_popen_when_create_tmpdir_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queue_dir = tmp_path / "queue"
        (queue_dir / ".claude_task_runner" / "state").mkdir(parents=True)
        cfg_dir = tmp_path / "claude_other"
        cfg_dir.mkdir()

        popen_called = False

        def fail_create(_user: str, _path: Path) -> None:
            raise AsUserError("mkdir tmpdir as 'other-worker' exited 1: Permission denied")

        def fail_popen(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal popen_called
            popen_called = True
            raise AssertionError("Popen must not run if tmpdir creation failed")

        monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(dispatcher_mod, "_resolve_self_user", lambda: "bill")
        monkeypatch.setattr(dispatcher_mod, "user_home", lambda _u: Path("/home/other-worker"))
        monkeypatch.setattr(dispatcher_mod, "create_worker_tmpdir", fail_create)

        with (
            patch("subprocess.Popen", side_effect=fail_popen),
            patch("claude_task_runner.claude_init.ensure_initialized"),
        ):
            outcome = dispatcher_mod.dispatch(
                task=_make_task("t3"),
                state=TaskState(task_id="t3"),
                plan=_plan(),
                queue_dir=queue_dir,
                clock=_FrozenClock(),
                claude_executable="claude",
                claude_config_dir=str(cfg_dir),
                linux_user="other-worker",
                account="work",
                persist_state=False,
                **_default_settings_kwargs(),
            )

        assert not popen_called
        assert outcome.new_state.status == "deferred"
