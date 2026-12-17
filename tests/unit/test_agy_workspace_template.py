"""An ``agy`` task runs in a workspace of the backend's, not in its ``working_dir``.

The queue's tasks name worktrees of the operator's repository, which an ``agy``
worker may not run in (``backends.agy.workspace``). ``[backends.agy].workspace_template``
names a directory per task instead; the dispatch uses it for the whole attempt and
records it, so a resume, an adoption and the silent reaper use the same one.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from claude_task_runner.backends.agy import AgyBackend
from claude_task_runner.backends.agy.settings import AgySettings
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.clock import FakeClock
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.paths import TaskTemplateError, render_task_template
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import load_state, state_path_for, write_state_atomic
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.runner.workspace import attempt_workspace
from claude_task_runner.supervisor.reconcile_silent import reap_silent_orphans_tick

from .test_reap_silent_three_layer import _now, _queue, _seed_task_and_state
from .test_reap_silent_three_layer import _settings as _reaper_settings

TASK = Task(id="042-x", title="t", prompt="p", working_dir=Path("/repo/.claude/worktrees/042-x"))
FRESH = SpawnPlan(ResumeStrategy.FRESH, None, "p", [])
RESUME = SpawnPlan(ResumeStrategy.RESUME, "s", "go on", [])


def _settings(template: str) -> Settings:
    data = load_defaults()
    data["backends"] = {"agy": {"workspace_template": template}}
    return Settings.model_validate(data)


class TestTheTemplate:
    def test_it_substitutes_the_task_id(self) -> None:
        assert render_task_template("/w/{task_id}", "042-x", "[k]") == Path("/w/042-x")

    def test_a_blank_template_is_none(self) -> None:
        assert render_task_template("  ", "042-x", "[k]") is None

    def test_another_placeholder_is_refused_naming_the_setting(self) -> None:
        with pytest.raises(TaskTemplateError, match=r"\[k\]='/w/\{taskid\}' references unknown"):
            render_task_template("/w/{taskid}", "042-x", "[k]")

    @pytest.mark.parametrize(
        ("template", "match"),
        [
            ("/w/{taskid}", "unknown placeholder 'taskid'"),
            ("/w/{task_id", "is not a valid format string"),
            ("work/{task_id}", "is not an absolute path"),
        ],
    )
    def test_a_bad_agy_template_is_refused_when_the_settings_load(
        self, template: str, match: str
    ) -> None:
        with pytest.raises(ValidationError, match=match):
            AgySettings(workspace_template=template)

    def test_a_home_relative_template_loads(self) -> None:
        assert AgySettings(workspace_template="~/work/{task_id}").workspace_template


class TestTheBackendNamesIt:
    def test_agy_renders_its_template(self) -> None:
        got = AgyBackend().workspace(TASK, _settings("/srv/agy-work/{task_id}"))
        assert got == Path("/srv/agy-work/042-x")

    def test_agy_without_a_template_runs_in_the_task_s_own(self) -> None:
        assert AgyBackend().workspace(TASK, _settings("")) is None

    def test_claude_runs_in_the_task_s_own(self) -> None:
        assert ClaudeBackend().workspace(TASK, _settings("/srv/agy-work/{task_id}")) is None


class TestWhichOneAnAttemptUses:
    def _state(self, account: str | None) -> TaskState:
        return TaskState(
            task_id=TASK.id, session_id="s", session_account=account, workspace="/old/042-x"
        )

    def _got(self, plan: SpawnPlan, state: TaskState, settings: Any = None) -> Path | None:
        settings = _settings("/srv/agy-work/{task_id}") if settings is None else settings
        return attempt_workspace(TASK, state, plan, AgyBackend(), settings, "ag.3p")

    def test_a_resume_on_the_session_s_account_runs_where_the_session_ran(self) -> None:
        assert self._got(RESUME, self._state("ag.3p")) == Path("/old/042-x")

    def test_a_resume_elsewhere_runs_where_the_backend_says(self) -> None:
        assert self._got(RESUME, self._state("ag.gemini")) == Path("/srv/agy-work/042-x")

    def test_a_fresh_start_runs_where_the_backend_says(self) -> None:
        assert self._got(FRESH, self._state("ag.3p")) == Path("/srv/agy-work/042-x")

    def test_the_state_puts_it_in_place_of_the_working_dir(self) -> None:
        assert self._state("a").in_its_workspace(TASK).working_dir == Path("/old/042-x")
        assert TaskState(task_id=TASK.id).in_its_workspace(TASK) is TASK


def test_the_silent_reaper_looks_for_activity_in_the_workspace(tmp_path: Path) -> None:
    qd = _queue(tmp_path)
    started = _now() - timedelta(seconds=3600)
    _seed_task_and_state(
        qd,
        "t-ws",
        started_at=started,
        last_heartbeat_at=_now() - timedelta(seconds=2000),
        pid=42,
        working_dir=tmp_path / "operator-wt",
    )
    path = state_path_for(qd, "t-ws")
    write_state_atomic(load_state(path).model_copy(update={"workspace": "/srv/w/t-ws"}), path)
    looked: list[Path] = []

    def mtime(where: Path, _when: Any) -> float | None:
        looked.append(where)
        return (_now() - timedelta(seconds=60)).timestamp()

    results = reap_silent_orphans_tick(
        qd,
        {"t-ws"},
        settings=_reaper_settings(alert=300, kill=900, fs_window=600),
        clock=FakeClock(_now()),
        fs_mtime_fn=mtime,
    )
    assert looked == [Path("/srv/w/t-ws")]
    assert results == []
    assert load_state(path).status == "running"
