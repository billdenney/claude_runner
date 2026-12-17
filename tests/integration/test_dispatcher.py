"""Integration tests for runner.dispatcher using the fake claude shim.

The shim at ``tests/fixtures/claude_shim/claude`` masquerades as the
claude binary; tests parameterize its behavior via env vars so each
scenario exercises a different code path without modifying the shim
itself.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from claude_task_runner.backends.base import SpawnRequest
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.clock import RealClock
from claude_task_runner.config.schema import (
    DispatchSettings,
    HookSettings,
    TaskCapsSettings,
)
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import (
    DispatchOutcome,
    dispatch,
)
from claude_task_runner.runner.session import (
    ResumeStrategy,
    SpawnPlan,
)

SHIM_PATH = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "queue"
    qd.mkdir()
    queue_runtime_dir(qd)  # ensure subdirs exist
    return qd


@pytest.fixture
def task() -> Task:
    return Task(
        id="001-foo",
        title="Foo",
        prompt="Do the foo",
        model="claude-opus-4-7",
        allowed_tools=["Read", "Write"],
    )


@pytest.fixture
def fresh_plan(task: Task) -> SpawnPlan:
    return SpawnPlan(
        strategy=ResumeStrategy.FRESH,
        session_id=None,
        prompt=task.prompt,
        extra_args=[],
    )


def _caps(
    *, max_tokens: int = 0, max_duration: float = 0, alert: float = 60, kill: float = 0
) -> TaskCapsSettings:
    return TaskCapsSettings(
        max_tokens_per_task=max_tokens,
        max_duration_s_per_task=max_duration,
        heartbeat_silence_alert_s=alert,
        heartbeat_silence_kill_s=kill,
    )


def _hooks(*, pre: str = "", post: str = "") -> HookSettings:
    return HookSettings(
        pre_dispatch_command=pre,
        pre_dispatch_timeout_s=10,
        post_dispatch_command=post,
        post_dispatch_timeout_s=10,
    )


@pytest.fixture
def reset_shim_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wipe SHIM_* env so each test starts fresh."""
    for key in list(os.environ):
        if key.startswith("SHIM_"):
            monkeypatch.delenv(key)


def build_argv(
    task: Task,
    plan: SpawnPlan,
    *,
    claude_executable: str = "claude",
    add_dirs: list[Path] | None = None,
) -> list[str]:
    """The argv the ``claude`` backend builds for one attempt of ``task``."""
    return ClaudeBackend().build_argv(
        SpawnRequest(
            task=task,
            plan=plan,
            executable=claude_executable,
            add_dirs=list(add_dirs or []),
            model=task.model,
            effort=task.effort,
            config_dir="",
        )
    )


class TestBuildArgv:
    def test_fresh_argv(self, task: Task, fresh_plan: SpawnPlan) -> None:
        argv = build_argv(task, fresh_plan, claude_executable="claude")
        assert argv[0] == "claude"
        assert "--print" in argv
        assert "--output-format=stream-json" in argv
        assert "--verbose" in argv
        assert "--model" in argv
        assert "--allowedTools" in argv
        # Autonomous dispatch must accept edits up-front; the default
        # permission policy blocks Write/Edit/Bash-redirect with
        # "permissions not yet granted" prompts that ``--print`` cannot
        # honour. See the comment in build_argv() for the observed
        # symptom (task 130-lowe_2009_omalizumab on 2026-05-21).
        assert "--permission-mode" in argv
        idx = argv.index("--permission-mode")
        assert argv[idx + 1] == "acceptEdits"
        assert argv[-1] == task.prompt
        assert "--resume" not in argv

    def test_resume_argv_includes_session(self, task: Task) -> None:
        plan = SpawnPlan(
            strategy=ResumeStrategy.RESUME,
            session_id="sess-abc",
            prompt="Continue.",
            extra_args=[],
        )
        argv = build_argv(task, plan, claude_executable="claude")
        assert "--resume" in argv
        idx = argv.index("--resume")
        assert argv[idx + 1] == "sess-abc"
        assert argv[-1] == "Continue."

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_effort_is_passed_once_before_the_prompt(
        self, fresh_plan: SpawnPlan, effort: str
    ) -> None:
        """Without --effort, claude runs at its per-model default (medium for
        claude-opus-5-5 in Claude Code 2.1.281) whatever the task asks for,
        which is how every dispatch ran until 2026-09-26 (ADR-0010)."""
        task = Task(id="x", title="x", prompt="p", effort=effort, allowed_tools=["Read"])
        argv = build_argv(task, fresh_plan, claude_executable="claude")
        assert argv.count("--effort") == 1
        idx = argv.index("--effort")
        assert argv[idx + 1] == effort
        assert idx < argv.index("--allowedTools") < argv.index("--")

    def test_effort_is_passed_on_resume(self, task: Task) -> None:
        """A resumed session gets the task's effort too: the flag sets the
        effort for the process's requests, not for the transcript."""
        plan = SpawnPlan(
            strategy=ResumeStrategy.RESUME,
            session_id="sess-abc",
            prompt="Continue.",
            extra_args=[],
        )
        argv = build_argv(task, plan, claude_executable="claude")
        assert argv[argv.index("--effort") + 1] == task.effort

    def test_task_default_effort_is_passed(self, fresh_plan: SpawnPlan) -> None:
        """A task that leaves effort out runs at the Task default, not at
        whatever the CLI would pick for the model."""
        task = Task(id="x", title="x", prompt="p")
        argv = build_argv(task, fresh_plan, claude_executable="claude")
        assert argv[argv.index("--effort") + 1] == "medium"

    def test_no_tools_omits_flag(self) -> None:
        task = Task(id="x", title="x", prompt="p", allowed_tools=[])
        plan = SpawnPlan(
            strategy=ResumeStrategy.FRESH,
            session_id=None,
            prompt="p",
            extra_args=[],
        )
        argv = build_argv(task, plan, claude_executable="claude")
        assert "--allowedTools" not in argv

    def test_settings_json_grants_bash_git_rscript(self, task: Task, fresh_plan: SpawnPlan) -> None:
        """The autonomous dispatch must be allowed to run ``git`` and
        ``Rscript`` from the start. Without ``permissions.allow`` for
        those Bash patterns, ``acceptEdits`` would only auto-grant
        Write/Edit and the agent would exit via ``end_turn`` with the
        model on disk but never committed (observed 2026-05-21 with
        task ``130-lowe_2009_omalizumab``). The runner always emits a
        ``--settings`` JSON document with the additive allow list;
        Claude Code merges it with any project-local
        ``settings.local.json`` so per-repo configs are not clobbered.
        """
        import json

        argv = build_argv(task, fresh_plan, claude_executable="claude")
        assert "--settings" in argv
        idx = argv.index("--settings")
        settings_arg = argv[idx + 1]
        # Settings arg is a JSON string (single-arg shell-friendly form).
        payload = json.loads(settings_arg)
        allow = payload["permissions"]["allow"]
        # The four patterns are the minimum needed for Phase 4
        # (convention check), Phase 5 (vignette render), and Phase 6
        # (registry regen + git commit + push) of /extract-literature-model.
        assert "Bash(git *)" in allow
        assert "Bash(Rscript *)" in allow
        assert "Bash(R *)" in allow
        assert "Bash(make *)" in allow

    def test_no_add_dirs_omits_flag(self, task: Task, fresh_plan: SpawnPlan) -> None:
        argv = build_argv(task, fresh_plan, claude_executable="claude")
        assert "--add-dir" not in argv

    def test_add_dirs_emit_one_flag_per_path(self, task: Task, fresh_plan: SpawnPlan) -> None:
        dirs = [Path("/a/queue"), Path("/b/shared"), Path("/c/data")]
        argv = build_argv(
            task,
            fresh_plan,
            claude_executable="claude",
            add_dirs=dirs,
        )
        # One `--add-dir <path>` per resolved entry; appears before `--`.
        assert argv.count("--add-dir") == 3
        idx0 = argv.index("--add-dir")
        # The three flags should be contiguous (--add-dir, /a/queue, --add-dir, /b/shared, ...).
        assert argv[idx0 : idx0 + 6] == [
            "--add-dir",
            "/a/queue",
            "--add-dir",
            "/b/shared",
            "--add-dir",
            "/c/data",
        ]
        # `--` separator must still come after all flags.
        assert "--" in argv
        assert argv.index("--") > idx0 + 5
        assert argv[-1] == task.prompt


class TestDispatchSuccess:
    def test_full_success_path(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-xyz")
        monkeypatch.setenv("SHIM_INPUT_TOKENS", "100")
        monkeypatch.setenv("SHIM_OUTPUT_TOKENS", "50")
        monkeypatch.setenv("SHIM_COST_USD", "0.42")

        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )

        assert outcome.run_record.attempt == 1
        assert outcome.run_record.error is None
        assert outcome.run_record.stop_reason == "end_turn"
        assert outcome.run_record.usage.input_tokens == 100
        assert outcome.run_record.usage.output_tokens == 50
        assert outcome.run_record.cost_usd == pytest.approx(0.42)
        assert outcome.run_record.killed_by_cap is None
        assert outcome.summary.session_id == "sess-xyz"

        assert outcome.new_state.status == "completed"
        assert outcome.new_state.session_id == "sess-xyz"
        assert outcome.new_state.attempts == 1

        # Verify state was persisted atomically.
        loaded = load_state(state_path_for(queue_dir, task.id))
        assert loaded == outcome.new_state

    def test_dispatch_logs_resolved_add_dirs(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The operator-facing dispatch log must surface the resolved
        --add-dir scope so they can verify what the spawned agent saw.
        Without this, debugging a "sandbox blocked my read" only has
        the per-task YAML to read; the runtime resolution is hidden.
        """
        extra = tmp_path / "shared"
        extra.mkdir()
        task_with_extra = task.model_copy(update={"additional_dirs": [extra]})

        import logging as _logging

        with caplog.at_level(_logging.INFO, logger="claude_task_runner.runner.dispatcher"):
            dispatch(
                backend=ClaudeBackend(),
                task=task_with_extra,
                state=TaskState(task_id=task_with_extra.id),
                plan=fresh_plan,
                queue_dir=queue_dir,
                clock=RealClock(),
                settings_caps=_caps(),
                settings_hooks=_hooks(),
                settings_dispatch=DispatchSettings(),
                claude_executable=str(SHIM_PATH),
            )

        dispatch_lines = [
            rec.getMessage() for rec in caplog.records if "[dispatch]" in rec.getMessage()
        ]
        assert dispatch_lines, "expected at least one [dispatch] log line"
        line = dispatch_lines[0]
        # Queue dir is always-on; per-task extra is included.
        assert str(queue_dir.resolve()) in line
        assert str(extra.resolve()) in line
        assert f"task_id={task_with_extra.id}" in line

    def test_state_running_then_completed_persists(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-1")
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )
        # Final state should be 'completed' (we don't see the intermediate
        # 'running' here, but the state path was written twice).
        assert outcome.new_state.status == "completed"

    def test_dispatcher_alive_at_lands_in_state(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        """The monitor thread writes ``dispatcher_alive_at`` on the
        running-state YAML so the supervisor's per-tick reaper can use
        it as the cheap Layer-2 liveness signal. Even a fast shim run
        should land the initial-write timestamp; without it the per-
        tick reaper would have to fall back to the heartbeat-only
        classifier for every healthy task."""
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-alive-it")
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )

        # The dispatcher_alive_at field is set by the monitor thread's
        # initial-write on start; it survives the finalize because
        # _finalize_state preserves fields not in its update set.
        assert outcome.new_state.dispatcher_alive_at is not None
        # Also persisted to disk (the running-state write under the
        # monitor lock was the last one before completion).
        loaded = load_state(state_path_for(queue_dir, task.id))
        assert loaded.dispatcher_alive_at is not None


class TestResumeAttemptCounting:
    """Every ``--resume`` counts toward ``[session].max_resume_attempts``,
    whatever its outcome, and a failed one is not retried fresh within the
    same attempt (ADR-0005, 2026-09-25 update)."""

    @staticmethod
    def _dispatch(
        task: Task, queue_dir: Path, state: TaskState, plan: SpawnPlan
    ) -> DispatchOutcome:
        # A dispatch is handed the state on disk, and starts only while it is still there.
        write_state_atomic(state, state_path_for(queue_dir, task.id))
        return dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=state,
            plan=plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )

    @staticmethod
    def _resume_plan() -> SpawnPlan:
        return SpawnPlan(
            strategy=ResumeStrategy.RESUME,
            session_id="sess-prev",
            prompt="Continue.",
            extra_args=[],
        )

    def test_a_successful_resume_counts(
        self,
        queue_dir: Path,
        task: Task,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-prev")
        prior = TaskState(task_id=task.id, session_id="sess-prev", resume_attempts=1)
        outcome = self._dispatch(task, queue_dir, prior, self._resume_plan())
        assert outcome.new_state.status == "completed"
        assert outcome.new_state.resume_attempts == 2

    def test_a_failed_resume_counts_and_is_not_retried_fresh(
        self,
        queue_dir: Path,
        task: Task,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_FAIL_FAST", "No conversation found with session ID: sess-prev")
        prior = TaskState(task_id=task.id, session_id="sess-prev", resume_attempts=1)
        outcome = self._dispatch(task, queue_dir, prior, self._resume_plan())
        assert outcome.new_state.status == "failed"
        assert outcome.new_state.resume_attempts == 2
        # One run, and it is the resume: nothing re-spawned fresh inside it.
        assert len(outcome.new_state.runs) == 1
        assert outcome.run_record.resumed_from_session == "sess-prev"

    def test_a_fresh_dispatch_leaves_the_count_alone(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-new")
        prior = TaskState(task_id=task.id, session_id="sess-prev", resume_attempts=3)
        outcome = self._dispatch(task, queue_dir, prior, fresh_plan)
        assert outcome.new_state.status == "completed"
        assert outcome.new_state.resume_attempts == 3
        assert outcome.run_record.resumed_from_session is None


class TestDispatchError:
    def test_missing_claude_binary(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
    ) -> None:
        """Parked, not raised: see ``tests/unit/test_dispatch_unstartable.py``."""
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable="this-binary-does-not-exist-1234",
        )
        assert outcome.new_state.status == "deferred"
        assert outcome.new_state.deferred_reason == (
            "cannot start the worker: claude binary not found: this-binary-does-not-exist-1234"
        )
        assert outcome.new_state.attempts == 0

    def test_shim_reports_error_marks_failed(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_IS_ERROR", "true")
        monkeypatch.setenv("SHIM_STOP_REASON", "rate_limit")
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "failed"
        assert outcome.run_record.stop_reason == "rate_limit"


class TestPreDispatchHook:
    def test_failed_pre_hook_aborts_dispatch(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        reset_shim_env: None,
    ) -> None:
        # A HARD hook failure (non-1 non-zero exit) aborts dispatch and is
        # recorded as a failure. NOTE: must NOT use `false` here — `false`
        # exits 1, which is now the hook's documented *deferral* code
        # (parked in `deferred`, see TestPreDispatchHookExitCodeRouting).
        # Use exit 2 to exercise the genuine hard-failure path.
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(pre="shell:exit 2"),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "failed"
        assert outcome.run_record.stop_reason == "pre_dispatch_hook_failed"
        assert outcome.run_record.attempt == 1

    def test_passing_pre_hook_continues(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        reset_shim_env: None,
    ) -> None:
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(pre="true"),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "completed"


class TestPostDispatchHook:
    def test_failed_post_hook_does_not_fail_task(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        reset_shim_env: None,
    ) -> None:
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(post="false"),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "completed"


class TestOutputEvidenceGate:
    """End-to-end checks for the ADR-0020 output-evidence gate when
    ``dispatch()`` runs with a real ``working_dir`` against the shim."""

    @staticmethod
    def _git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)

    def _init_repo(self, repo: Path) -> None:
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.email", "test@example.invalid")
        self._git(repo, "config", "user.name", "Test")
        (repo / "README.md").write_text("seed\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "seed")

    def test_running_state_records_the_pre_dispatch_sha(
        self,
        queue_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        """Every ``running`` write carries the worktree's HEAD from before the
        worker spawned, so a supervisor that adopts or finalizes the attempt
        after a restart can run the commit check (ADR-0025). Finalizing
        clears it."""
        repo = tmp_path / "wt"
        self._init_repo(repo)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=True
        ).stdout.strip()
        worktree_task = Task(id="997-pre-sha", title="SHA", prompt="p", working_dir=repo)
        running_shas: list[str | None] = []
        real_write = dispatcher_mod.write_state_atomic

        def _spy(state: TaskState, path: Path) -> None:
            if state.status == "running":
                running_shas.append(state.pre_dispatch_sha)
            real_write(state, path)

        monkeypatch.setattr(dispatcher_mod, "write_state_atomic", _spy)

        outcome = dispatch(
            backend=ClaudeBackend(),
            task=worktree_task,
            state=TaskState(task_id=worktree_task.id),
            plan=SpawnPlan(
                strategy=ResumeStrategy.FRESH, session_id=None, prompt="p", extra_args=[]
            ),
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
            adopt_workers=True,
        )

        assert len(running_shas) >= 2, running_shas
        assert set(running_shas) == {head}
        assert outcome.new_state.pre_dispatch_sha is None
        assert load_state(state_path_for(queue_dir, worktree_task.id)).pre_dispatch_sha is None

    def test_clean_exit_no_artifact_flips_to_failed(
        self,
        queue_dir: Path,
        tmp_path: Path,
        reset_shim_env: None,
    ) -> None:
        repo = tmp_path / "wt"
        self._init_repo(repo)
        worktree_task = Task(
            id="999-no-output",
            title="No output",
            prompt="Do nothing",
            working_dir=repo,
        )
        plan = SpawnPlan(
            strategy=ResumeStrategy.FRESH,
            session_id=None,
            prompt=worktree_task.prompt,
            extra_args=[],
        )
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=worktree_task,
            state=TaskState(task_id=worktree_task.id),
            plan=plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "failed"
        assert outcome.run_record.stop_reason == "end_turn_no_output"
        assert outcome.run_record.error is not None
        assert "no new commit" in outcome.run_record.error

    def test_declared_deliverable_satisfies_gate(
        self,
        queue_dir: Path,
        tmp_path: Path,
        reset_shim_env: None,
    ) -> None:
        repo = tmp_path / "wt"
        self._init_repo(repo)
        # Pre-existing deliverable. The shim produces no commit but the
        # declared path exists ⇒ gate passes.
        (repo / "out.R").write_text("# stub\n")
        worktree_task = Task(
            id="998-has-deliverable",
            title="Has deliverable",
            prompt="Do nothing",
            working_dir=repo,
            deliverable_paths=[Path("out.R")],
        )
        plan = SpawnPlan(
            strategy=ResumeStrategy.FRESH,
            session_id=None,
            prompt=worktree_task.prompt,
            extra_args=[],
        )
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=worktree_task,
            state=TaskState(task_id=worktree_task.id),
            plan=plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "completed"
        assert outcome.run_record.stop_reason == "end_turn"


class TestOutputGateSkippedWithoutWorkingDir:
    """Coverage B (audit dispatcher.py:986): a research-style task with
    ``working_dir is None`` must complete WITHOUT ever calling the
    output-evidence gate. The existing output-gate unit test asserts the
    *outcome* (status=completed); this asserts the stronger property the
    audit asked for — that ``_verify_output_evidence`` is never invoked,
    so the legacy non-worktree path is provably bypassed end-to-end
    through ``dispatch()`` against the shim."""

    def test_research_task_completes_without_gate_firing(
        self,
        queue_dir: Path,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-research")
        research_task = Task(
            id="700-research",
            title="Research only",
            prompt="Summarize the literature",
            working_dir=None,  # no worktree anchor → gate must be skipped
        )
        plan = fresh_plan.__class__(
            strategy=ResumeStrategy.FRESH,
            session_id=None,
            prompt=research_task.prompt,
            extra_args=[],
        )

        with mock.patch.object(
            dispatcher_mod,
            "_verify_output_evidence",
            side_effect=AssertionError("gate must not fire for working_dir=None"),
        ) as gate:
            outcome = dispatch(
                backend=ClaudeBackend(),
                task=research_task,
                state=TaskState(task_id=research_task.id),
                plan=plan,
                queue_dir=queue_dir,
                clock=RealClock(),
                settings_caps=_caps(),
                settings_hooks=_hooks(),
                claude_executable=str(SHIM_PATH),
            )

        gate.assert_not_called()
        # The clean ``end_turn`` exit is honoured as completed, exactly
        # as the legacy non-worktree path did before ADR-0020.
        assert outcome.new_state.status == "completed"
        assert outcome.run_record.stop_reason == "end_turn"


class TestSpawnUsesNewSession:
    """BUG #2 (orphan-child leak): the dispatcher must spawn the
    ``claude`` subprocess with ``start_new_session=True`` so a cap-kill
    can ``os.killpg`` the whole process group and reap children the
    agent forked. Without the new session the subprocess shares the
    supervisor's group and a group-kill would be unsafe / ineffective."""

    def test_popen_called_with_start_new_session(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-newsess")

        real_popen = dispatcher_mod.subprocess.Popen
        captured: dict[str, object] = {}

        def _spy_popen(*args: object, **kwargs: object) -> object:
            captured.update(kwargs)
            return real_popen(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(dispatcher_mod.subprocess, "Popen", side_effect=_spy_popen):
            outcome = dispatch(
                backend=ClaudeBackend(),
                task=task,
                state=TaskState(task_id=task.id),
                plan=fresh_plan,
                queue_dir=queue_dir,
                clock=RealClock(),
                settings_caps=_caps(),
                settings_hooks=_hooks(),
                claude_executable=str(SHIM_PATH),
            )

        assert captured.get("start_new_session") is True
        # Sanity: the real subprocess still ran to completion.
        assert outcome.new_state.status == "completed"

    def test_spawned_argv_carries_the_task_effort(
        self,
        queue_dir: Path,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        """The effort reaches the process dispatch actually spawns, not just
        build_argv's return value."""
        task = Task(id="001-foo", title="Foo", prompt="Do the foo", effort="xhigh")
        real_popen = dispatcher_mod.subprocess.Popen
        spawned: list[list[str]] = []

        def _spy_popen(args: list[str], **kwargs: object) -> object:
            spawned.append(list(args))
            return real_popen(args, **kwargs)  # type: ignore[call-overload]

        with mock.patch.object(dispatcher_mod.subprocess, "Popen", side_effect=_spy_popen):
            dispatch(
                backend=ClaudeBackend(),
                task=task,
                state=TaskState(task_id=task.id),
                plan=fresh_plan,
                queue_dir=queue_dir,
                clock=RealClock(),
                settings_caps=_caps(),
                settings_hooks=_hooks(),
                claude_executable=str(SHIM_PATH),
            )

        [argv] = [a for a in spawned if a and a[0] == str(SHIM_PATH)]
        assert argv[argv.index("--effort") + 1] == "xhigh"


class TestPidPersistFailureSurfaces:
    """BUG #5 (PID-persist failure under-logged): when the second
    state write (the one that records the subprocess pid for the
    silent-orphan reaper) fails, the dispatch must NOT abort — the
    subprocess is already running — but it must escalate to an ERROR
    log carrying an unmistakable ``UNTRACKED-PID`` marker so an operator
    can grep for attempts that won't be pid-reapable."""

    def test_pid_write_failure_logs_error_and_continues(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-untracked")

        # Fail exactly the first pid-recording write (a transient disk
        # hiccup). The status=running write before it and every write
        # after it succeed, so this isolates the pid-persist failure
        # path without breaking the rest of dispatch.
        real_write = dispatcher_mod.write_state_atomic
        state_holder = {"pid_write_failed": False}

        def _selective_write(state: object, path: object) -> None:
            if getattr(state, "pid", None) is not None and not state_holder["pid_write_failed"]:
                state_holder["pid_write_failed"] = True
                raise OSError("simulated disk full on pid write")
            real_write(state, path)  # type: ignore[arg-type]

        with (
            mock.patch.object(dispatcher_mod, "write_state_atomic", side_effect=_selective_write),
            caplog.at_level(logging.ERROR, logger="claude_task_runner.runner.dispatcher"),
        ):
            outcome = dispatch(
                backend=ClaudeBackend(),
                task=task,
                state=TaskState(task_id=task.id),
                plan=fresh_plan,
                queue_dir=queue_dir,
                clock=RealClock(),
                settings_caps=_caps(),
                settings_hooks=_hooks(),
                claude_executable=str(SHIM_PATH),
            )

        # Dispatch continued to a normal completion despite the failed
        # pid write.
        assert outcome.new_state.status == "completed"
        error_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("UNTRACKED-PID" in m and task.id in m for m in error_msgs), (
            f"expected an UNTRACKED-PID error log, got: {error_msgs}"
        )


class TestCapKillSigtermIgnoringSubprocess:
    """The 2026-06-13 zombie post-mortem: the dispatcher's ``_terminate``
    must SIGKILL the process group when the subprocess ignores SIGTERM.
    A real ``claude --print`` can wedge with SIGTERM queued behind a
    blocking ``Bash(git push)`` waitpid, leaving the dispatcher's
    SIGTERM unanswered. Without the PG-wide SIGKILL escalation +
    post-kill ``wait`` verification, the dispatcher would finalize the
    attempt as ``killed_by_cap=duration`` with the subprocess STILL
    alive — locking the slot for the live runs observed at the
    incident: ``frompeople-903-farrell_2013`` survived 30+ hours after
    the bogus kill notice.

    This integration test parameterises the shim to install
    ``signal.SIG_IGN`` for SIGTERM, then trips the duration cap. The
    expectations encode the post-fix contract: the run record reports
    ``killed_by_cap``, the state is terminal (slot reclaimable), and
    the recorded pid is cleared (the verified-dead path).
    """

    @pytest.mark.slow
    def test_cap_kill_falls_through_to_sigkill_on_sigterm_ignorer(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
        monkeypatch: pytest.MonkeyPatch,
        reset_shim_env: None,
    ) -> None:
        # Shim ignores SIGTERM and sleeps 0.4s between events. With
        # max_duration=0.5s the cap fires on the second assistant event
        # (~0.8s in). Total assistant messages set high so the shim
        # won't naturally exit during the SIGTERM grace window.
        monkeypatch.setenv("SHIM_IGNORE_SIGTERM", "1")
        monkeypatch.setenv("SHIM_SLEEP_BETWEEN_S", "0.4")
        monkeypatch.setenv("SHIM_NUM_ASSISTANT_MSGS", "50")
        monkeypatch.setenv("SHIM_SESSION_ID", "sess-cap-sigign")

        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(max_duration=0.5),
            settings_hooks=_hooks(),
            claude_executable=str(SHIM_PATH),
        )

        # Cap-kill ran the full SIGTERM → 5s wait → SIGKILL → 2s verify
        # path and the verify wait succeeded (SIGKILL is uncatchable).
        # The finalize then writes a terminal state: status="failed",
        # killed_by_cap="duration", pid=None.
        assert outcome.new_state.status == "failed"
        assert outcome.run_record.killed_by_cap == "duration"
        assert outcome.new_state.pid is None
        # Belt: the state file on disk agrees with the in-memory state.
        persisted = load_state(state_path_for(queue_dir, task.id))
        assert persisted.status == "failed"
        assert persisted.pid is None


class TestPreDispatchHookExitCodeRouting:
    """The dispatcher honors the pre-dispatch hook's documented exit-code
    contract (ADR-0013 / the popPK queue's ``setup_worktree.sh``):

    * ``exit 1``     -> transient DEFER: park in ``deferred`` with a
                        re-check cooldown, never counted toward the
                        circuit breaker.
    * other non-zero -> HARD failure: recorded as a failure run, eligible
                        for the breaker like any other dispatch failure.

    Regression guard for 5 live tasks (June 2026) that died as
    ``failed_circuit_breaker`` while merely awaiting paper re-acquisition.
    """

    def test_exit1_hook_parks_task_deferred(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
    ) -> None:
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(pre="shell:exit 1"),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "deferred"
        assert outcome.new_state.runs == []  # not counted toward the breaker
        assert outcome.new_state.attempts == 0  # a defer is not an attempt
        assert outcome.new_state.deferral_count == 1
        assert outcome.new_state.next_eligible_at is not None
        # Persisted to disk as deferred.
        persisted = load_state(state_path_for(queue_dir, task.id))
        assert persisted.status == "deferred"

    def test_exit2_hook_is_hard_failure(
        self,
        queue_dir: Path,
        task: Task,
        fresh_plan: SpawnPlan,
    ) -> None:
        outcome = dispatch(
            backend=ClaudeBackend(),
            task=task,
            state=TaskState(task_id=task.id),
            plan=fresh_plan,
            queue_dir=queue_dir,
            clock=RealClock(),
            settings_caps=_caps(),
            settings_hooks=_hooks(pre="shell:exit 2"),
            claude_executable=str(SHIM_PATH),
        )
        assert outcome.new_state.status == "failed"
        assert len(outcome.new_state.runs) == 1
        assert outcome.new_state.runs[0].stop_reason == "pre_dispatch_hook_failed"
        assert outcome.new_state.attempts == 1
