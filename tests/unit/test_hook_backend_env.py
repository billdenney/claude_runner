"""The pre-dispatch hook is told which backend runs the attempt, through which account, as whom."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_task_runner.config.schema import HookSettings
from claude_task_runner.queue.schema import Task
from claude_task_runner.runner import hooks as hooks_mod

NAMES = ("TASK_BACKEND", "TASK_ACCOUNT", "TASK_LINUX_USER", "TASK_WORKING_DIR", "TASK_ID")


def _settings(command: str) -> HookSettings:
    return HookSettings(
        pre_dispatch_command=command,
        pre_dispatch_timeout_s=30,
        post_dispatch_command=command,
        post_dispatch_timeout_s=30,
    )


def _task(tmp_path: Path) -> Task:
    return Task(id="t1", title="t", prompt="p", working_dir=tmp_path / "work")


def _report(tmp_path: Path) -> str:
    fields = "|".join(f"{name}=${name}" for name in NAMES)
    return f'shell:printf "%s" "{fields}" > {tmp_path / "seen.txt"}'


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


def test_the_hook_gets_the_backend_the_account_and_the_user(tmp_path: Path) -> None:
    result = hooks_mod.run_pre_dispatch(
        _settings(_report(tmp_path)),
        _task(tmp_path),
        attempt=1,
        backend="agy",
        account="work-agy.3p",
        linux_user="agy-worker",
    )
    assert result is not None and result.exit_code == 0, result
    assert (tmp_path / "seen.txt").read_text() == (
        f"TASK_BACKEND=agy|TASK_ACCOUNT=work-agy.3p|TASK_LINUX_USER=agy-worker|"
        f"TASK_WORKING_DIR={tmp_path / 'work'}|TASK_ID=t1"
    )


def test_a_claude_account_run_by_the_supervisors_own_user_has_an_empty_user(
    tmp_path: Path,
) -> None:
    hooks_mod.run_pre_dispatch(
        _settings(_report(tmp_path)),
        _task(tmp_path),
        attempt=1,
        backend="claude",
        account="personal",
        linux_user=None,
    )
    assert (
        (tmp_path / "seen.txt")
        .read_text()
        .startswith("TASK_BACKEND=claude|TASK_ACCOUNT=personal|TASK_LINUX_USER=|")
    )


def test_the_post_dispatch_hook_gets_the_backend_account_and_user_too(tmp_path: Path) -> None:
    """A post-dispatch hook that runs git in an agy workspace must run it as that user, so
    it is told who that is."""
    settings = HookSettings(
        pre_dispatch_command="",
        pre_dispatch_timeout_s=10,
        post_dispatch_command=f'shell:echo "$TASK_BACKEND|$TASK_ACCOUNT|$TASK_LINUX_USER" > {tmp_path / "post.txt"}',
        post_dispatch_timeout_s=10,
    )
    result = hooks_mod.run_post_dispatch(
        settings,
        _task(tmp_path),
        attempt=1,
        session_id=None,
        backend="agy",
        account="work-agy.3p",
        linux_user="agy-worker",
    )
    assert result is not None and result.exit_code == 0, result
    assert (tmp_path / "post.txt").read_text() == "agy|work-agy.3p|agy-worker\n"


def test_a_caller_that_names_no_backend_adds_none_of_the_variables(tmp_path: Path) -> None:
    hooks_mod.run_pre_dispatch(_settings(_report(tmp_path)), _task(tmp_path), attempt=1)
    assert (
        (tmp_path / "seen.txt")
        .read_text()
        .startswith("TASK_BACKEND=|TASK_ACCOUNT=|TASK_LINUX_USER=|")
    )


def test_a_post_dispatch_call_that_names_no_backend_adds_none_of_the_variables(
    tmp_path: Path,
) -> None:
    hooks_mod.run_post_dispatch(
        _settings(_report(tmp_path)), _task(tmp_path), attempt=1, session_id=None
    )
    assert (
        (tmp_path / "seen.txt")
        .read_text()
        .startswith("TASK_BACKEND=|TASK_ACCOUNT=|TASK_LINUX_USER=|")
    )


def test_the_dispatch_gives_the_pre_dispatch_hook_its_backend_account_and_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through ``dispatch``: the real call that runs the hook ahead of a worker."""
    from claude_task_runner.backends.claude import ClaudeBackend
    from claude_task_runner.clock import FakeClock
    from claude_task_runner.config.schema import FailureClassifierSettings, TaskCapsSettings
    from claude_task_runner.queue.schema import TaskState
    from claude_task_runner.queue.store import queue_runtime_dir
    from claude_task_runner.runner.dispatcher import dispatch
    from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan

    queue = tmp_path / "queue"
    queue.mkdir()
    queue_runtime_dir(queue)
    task = _task(tmp_path)
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: f"/usr/bin/{name}")
    seen: dict[str, str] = {}

    def fake_run(settings: object, task: Task, **kwargs: object) -> None:
        seen.update({k: str(v) for k, v in kwargs.items()})
        raise RuntimeError("stop after the hook")  # nothing else of the dispatch is under test

    monkeypatch.setattr(hooks_mod, "run_pre_dispatch", fake_run)
    with pytest.raises(RuntimeError, match="stop after the hook"):
        dispatch(
            task=task,
            state=TaskState(task_id=task.id),
            plan=SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, []),
            queue_dir=queue,
            clock=FakeClock(datetime(2026, 12, 12, tzinfo=UTC)),
            settings_caps=TaskCapsSettings(
                max_tokens_per_task=0,
                max_duration_s_per_task=0,
                heartbeat_silence_alert_s=60,
                heartbeat_silence_kill_s=0,
            ),
            settings_hooks=_settings("true"),
            settings_failure_classifier=FailureClassifierSettings(
                failure_circuit_breaker_threshold=3, deferral_recheck_cooldown_s=60
            ),
            account="personal",
            linux_user=None,
            backend=ClaudeBackend(),
        )
    assert (seen["backend"], seen["account"], seen["linux_user"]) == ("claude", "personal", "None")


def _source_report(tmp_path: Path) -> str:
    return (
        'shell:printf "%s|%s" "$TASK_WORKING_DIR" "$TASK_SOURCE_WORKING_DIR" '
        f"> {tmp_path / 'seen.txt'}"
    )


@pytest.mark.parametrize("hook", ["pre", "post"])
def test_a_backend_s_workspace_comes_with_the_task_s_own_dir_as_the_source(
    tmp_path: Path, hook: str
) -> None:
    run = hooks_mod.run_pre_dispatch if hook == "pre" else hooks_mod.run_post_dispatch
    task = _task(tmp_path).model_copy(update={"working_dir": Path("/srv/agy-work/t1")})
    run(
        _settings(_source_report(tmp_path)),
        task,
        attempt=1,
        session_id=None,
        source_working_dir=tmp_path / "work",
    )
    assert (tmp_path / "seen.txt").read_text() == f"/srv/agy-work/t1|{tmp_path / 'work'}"


def test_without_a_workspace_the_source_is_the_working_dir(tmp_path: Path) -> None:
    hooks_mod.run_pre_dispatch(_settings(_source_report(tmp_path)), _task(tmp_path), attempt=1)
    assert (tmp_path / "seen.txt").read_text() == f"{tmp_path / 'work'}|{tmp_path / 'work'}"
