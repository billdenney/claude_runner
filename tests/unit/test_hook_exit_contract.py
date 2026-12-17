"""The pre-dispatch hook's exit-code contract (ADR-0026, ADR-0042).

``runner.hooks.classify_pre_dispatch`` reads one hook result into what the
dispatcher does: proceed, wait (exit 1), hold on input files (exit 66, with
``BLOCKED_ON: <absolute path>`` lines on stdout), hold for review (exit 79,
with ``NOT_NEEDED: <reason>`` lines), or record a hard failure. An exit 66 or
79 without its lines breaks the contract and must fail loud, as a hard
failure with a reason that says what was missing, never as a silent hold.

The second half drives :func:`runner.dispatcher.dispatch` with real shell
hooks, so the whole path from exit code to the state on disk is pinned.
"""

from __future__ import annotations

import hashlib
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.clock import Clock, RealClock
from claude_task_runner.config.schema import (
    FailureClassifierSettings,
    HookSettings,
    TaskCapsSettings,
)
from claude_task_runner.queue.schema import InputFingerprint, Task, TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    write_state_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner.dispatcher import DispatchOutcome
from claude_task_runner.runner.holds import CTIME_SLACK_NS, InputChange, input_change
from claude_task_runner.runner.hooks import (
    EXIT_BLOCKED_ON_INPUT,
    EXIT_DEFER,
    EXIT_NOT_NEEDED,
    HookResult,
    PreDispatchVerdict,
    classify_pre_dispatch,
)
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan

SHIM_PATH = Path(__file__).parent.parent / "fixtures" / "claude_shim" / "claude"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


class _StaticClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


def _result(
    exit_code: int, stdout: str = "", stderr: str = "", *, timed_out: bool = False
) -> HookResult:
    return HookResult(
        command="hook",
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_s=0.0,
        timed_out=timed_out,
    )


class TestExitCodes:
    def test_codes_are_the_documented_ones(self) -> None:
        assert (EXIT_DEFER, EXIT_BLOCKED_ON_INPUT, EXIT_NOT_NEEDED) == (1, 66, 79)


class TestClassify:
    def test_no_hook_proceeds(self) -> None:
        assert classify_pre_dispatch(None) == PreDispatchVerdict("proceed")

    def test_exit_0_proceeds_whatever_it_prints(self) -> None:
        result = _result(0, stdout="BLOCKED_ON: /q/a.pdf\n")
        assert classify_pre_dispatch(result) == PreDispatchVerdict("proceed")

    def test_exit_1_defers(self) -> None:
        assert classify_pre_dispatch(_result(1, stderr="DEFERRED")) == PreDispatchVerdict("defer")

    def test_exit_66_names_each_path_once_in_order(self) -> None:
        stdout = (
            "progress line\n"
            "BLOCKED_ON: /q/papers/b.pdf\n"
            "BLOCKED_ON: /q/papers/a b.pdf\n"
            "BLOCKED_ON: /q/papers/b.pdf\n"
        )
        assert classify_pre_dispatch(_result(66, stdout=stdout)) == PreDispatchVerdict(
            "blocked_on_input", paths=("/q/papers/b.pdf", "/q/papers/a b.pdf")
        )

    def test_exit_66_folds_the_spellings_of_one_path(self) -> None:
        stdout = (
            "BLOCKED_ON: /q/papers/a.pdf\n"
            "BLOCKED_ON: /q/papers/./a.pdf\n"
            "BLOCKED_ON: /q//papers/b.pdf\n"
            "BLOCKED_ON: /q/papers/x/../a.pdf\n"
            "BLOCKED_ON: /q/papers/b.pdf/\n"
        )
        assert classify_pre_dispatch(_result(66, stdout=stdout)) == PreDispatchVerdict(
            "blocked_on_input", paths=("/q/papers/a.pdf", "/q/papers/b.pdf")
        )

    @pytest.mark.parametrize("tail", [" ", "\t", "  \t "])
    def test_exit_66_with_a_path_ending_in_whitespace_is_a_contract_failure(
        self, tail: str
    ) -> None:
        """Kept as written, the hold would wait for a file whose name ends in
        the whitespace and never end."""
        stdout = f"BLOCKED_ON: /q/good.pdf\nBLOCKED_ON: /q/papers/a.pdf{tail}\n"
        assert classify_pre_dispatch(_result(66, stdout=stdout)) == PreDispatchVerdict(
            "failed",
            reason=(
                "exit 66 (blocked on input) with a path that ends in whitespace: "
                f"{'BLOCKED_ON: /q/papers/a.pdf' + tail!r}; the hold would wait for a file "
                "of that exact name, so print the path without it"
            ),
        )

    def test_a_crlf_line_end_is_not_trailing_whitespace(self) -> None:
        stdout = "BLOCKED_ON: /q/a.pdf\r\nBLOCKED_ON: /q/b.pdf\r\n"
        assert classify_pre_dispatch(_result(66, stdout=stdout)) == PreDispatchVerdict(
            "blocked_on_input", paths=("/q/a.pdf", "/q/b.pdf")
        )

    def test_exit_66_without_a_path_is_a_contract_failure(self) -> None:
        verdict = classify_pre_dispatch(_result(66, stderr="BLOCKED_ON: /q/a.pdf"))
        assert verdict == PreDispatchVerdict(
            "failed",
            reason=(
                "exit 66 (blocked on input) named no file: stdout needs one "
                "'BLOCKED_ON: <absolute path>' line per file it waits for"
            ),
        )

    @pytest.mark.parametrize(
        "line",
        ["BLOCKED_ON: papers/a.pdf", "BLOCKED_ON: ", "BLOCKED_ON:/q/a.pdf", "BLOCKED_ON:  "],
    )
    def test_exit_66_with_a_bad_line_is_a_contract_failure(self, line: str) -> None:
        stdout = f"BLOCKED_ON: /q/good.pdf\n{line}\n"
        verdict = classify_pre_dispatch(_result(66, stdout=stdout))
        assert verdict == PreDispatchVerdict(
            "failed",
            reason=(
                f"exit 66 (blocked on input) with a malformed stdout line: {line!r}; "
                "each line must be 'BLOCKED_ON: <absolute path>'"
            ),
        )

    def test_exit_79_joins_its_reasons(self) -> None:
        stdout = "NOT_NEEDED: already extracted\nNOT_NEEDED:  as Foo_2020_bar.R \n"
        assert classify_pre_dispatch(_result(79, stdout=stdout)) == PreDispatchVerdict(
            "not_needed", reason="already extracted; as Foo_2020_bar.R"
        )

    @pytest.mark.parametrize("stdout", ["", "NOT_NEEDED: \n", "other\n"])
    def test_exit_79_without_a_reason_is_a_contract_failure(self, stdout: str) -> None:
        assert classify_pre_dispatch(_result(79, stdout=stdout)) == PreDispatchVerdict(
            "failed",
            reason="exit 79 (not needed) without a reason; stdout needs a 'NOT_NEEDED: <why>' line",
        )

    def test_exit_79_with_a_malformed_line_names_it(self) -> None:
        verdict = classify_pre_dispatch(_result(79, stdout="NOT_NEEDED:dup\n"))
        assert verdict.kind == "failed"
        assert verdict.reason == (
            "exit 79 (not needed) without a reason: 'NOT_NEEDED:dup'; stdout needs a "
            "'NOT_NEEDED: <why>' line"
        )

    @pytest.mark.parametrize("code", [2, 3, 65, 67, 78, 80, 126, 127, 255, -1])
    def test_any_other_code_is_a_plain_hard_failure(self, code: int) -> None:
        assert classify_pre_dispatch(_result(code)) == PreDispatchVerdict("failed")

    @pytest.mark.parametrize("code", [1, 66, 79])
    def test_a_timeout_is_a_hard_failure_whatever_the_code(self, code: int) -> None:
        result = _result(code, stdout="BLOCKED_ON: /q/a.pdf\nNOT_NEEDED: x\n", timed_out=True)
        assert classify_pre_dispatch(result) == PreDispatchVerdict("failed")

    def test_markers_with_exit_1_defer_and_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.runner.hooks"):
            verdict = classify_pre_dispatch(_result(1, stdout="BLOCKED_ON: /q/a.pdf\n"))
        assert verdict == PreDispatchVerdict("defer")
        assert [r.getMessage() for r in caplog.records] == [
            "pre-dispatch hook 'hook' printed BLOCKED_ON: lines but exited 1; they are read "
            "only with exit 66"
        ]


# ---------------------------------------------------------------------------
# dispatch(): from the hook's exit to the state on disk
# ---------------------------------------------------------------------------


@pytest.fixture
def queue_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A queue directory, with the claude shim's own settings cleared."""
    for key in list(os.environ):
        if key.startswith("SHIM_"):
            monkeypatch.delenv(key)
    qd = tmp_path / "queue"
    qd.mkdir()
    queue_runtime_dir(qd)
    return qd


def _task() -> Task:
    return Task(id="t1", title="T", prompt="p", model="claude-opus-4-7")


def _plan() -> SpawnPlan:
    return SpawnPlan(strategy=ResumeStrategy.FRESH, session_id=None, prompt="p", extra_args=[])


def _dispatch(
    queue_dir: Path, hook: str, state: TaskState | None = None, *, clock: Clock | None = None
) -> DispatchOutcome:
    if state is not None:
        # A dispatch is handed the state on disk, and starts only while it is still there.
        write_state_atomic(state, state_path_for(queue_dir, state.task_id))
    return dispatcher_mod.dispatch(
        backend=ClaudeBackend(),
        task=_task(),
        state=state if state is not None else TaskState(task_id="t1"),
        plan=_plan(),
        queue_dir=queue_dir,
        clock=clock or _StaticClock(NOW),
        settings_caps=TaskCapsSettings(
            max_tokens_per_task=0,
            max_duration_s_per_task=0,
            heartbeat_silence_alert_s=60,
            heartbeat_silence_kill_s=0,
        ),
        settings_hooks=HookSettings(
            pre_dispatch_command=hook,
            pre_dispatch_timeout_s=10,
            post_dispatch_command="",
            post_dispatch_timeout_s=10,
        ),
        settings_failure_classifier=FailureClassifierSettings(failure_circuit_breaker_threshold=3),
        claude_executable=str(SHIM_PATH),
    )


class TestDispatchRoutesEachExit:
    def test_exit_66_records_an_input_hold(
        self, queue_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        present = tmp_path / "stub.pdf"
        present.write_bytes(b"<html>paywall</html>")
        absent = tmp_path / "missing.pdf"
        # The stub is older than the hook by more than the slack, so it was
        # there, as it is, when the hook judged it.
        started = present.stat().st_ctime_ns + CTIME_SLACK_NS + 1
        monkeypatch.setattr(dispatcher_mod, "_wall_clock_ns", lambda: started)
        hook = (
            f"shell:echo 'BLOCKED_ON: {present}'; echo 'BLOCKED_ON: {absent}'; "
            "echo 'DEFERRED: t1 awaits re-acquisition' >&2; exit 66"
        )
        outcome = _dispatch(queue_dir, hook)
        state = load_state(state_path_for(queue_dir, "t1"))
        assert state == outcome.new_state
        assert outcome.run_record.stop_reason == "pre_dispatch_input_hold"
        assert state.status == "deferred"
        assert state.next_eligible_at is None
        assert (state.attempts, state.runs, state.deferral_count) == (0, [], 1)
        assert state.consecutive_hook_deferrals == 0
        assert state.last_turned_back_at == NOW
        assert state.deferred_reason == (
            f"input hold: waiting for a change to {present}, {absent}: "
            "DEFERRED: t1 awaits re-acquisition"
        )
        assert state.hold is not None
        assert (state.hold.kind, state.hold.since, state.hold.reason) == (
            "input",
            NOW,
            "DEFERRED: t1 awaits re-acquisition",
        )
        assert state.hold.inputs == [
            InputFingerprint(
                path=str(present),
                exists=True,
                size=20,
                mtime_ns=present.stat().st_mtime_ns,
                sha256=hashlib.sha256(b"<html>paywall</html>").hexdigest(),
            ),
            InputFingerprint(path=str(absent), exists=False),
        ]

    def test_a_file_that_lands_while_the_hook_runs_is_released_at_once(
        self, queue_dir: Path, tmp_path: Path
    ) -> None:
        """The hook decides the file is missing, then the file arrives before
        the runner fingerprints it. Recorded as it is, the hold would wait
        for a change that already happened; it is marked instead, and the
        next check releases it so the hook judges the file it now sees."""
        paper = tmp_path / "paper.pdf"
        hook = (
            f"shell:echo 'BLOCKED_ON: {paper}'; printf '%%PDF' > {paper}; "
            "echo 'DEFERRED: awaits the paper' >&2; exit 66"
        )
        state = _dispatch(queue_dir, hook).new_state
        assert state.hold is not None
        [fp] = state.hold.inputs
        assert (fp.path, fp.exists, fp.size, fp.changed_while_hook_ran) == (
            str(paper),
            True,
            4,
            True,
        )
        change = input_change(state.hold)
        assert change == InputChange([f"{paper} changed while the hook ran"], None)

    def test_exit_79_records_a_review_hold(self, queue_dir: Path) -> None:
        hook = "shell:echo 'NOT_NEEDED: already extracted as Foo_2020_bar.R'; exit 79"
        outcome = _dispatch(queue_dir, hook)
        state = outcome.new_state
        assert outcome.run_record.stop_reason == "pre_dispatch_review_hold"
        assert state.status == "deferred"
        assert state.next_eligible_at is None
        assert state.hold is not None
        assert (state.hold.kind, state.hold.reason, state.hold.inputs) == (
            "review",
            "already extracted as Foo_2020_bar.R",
            [],
        )
        assert state.deferred_reason == (
            "review hold: already extracted as Foo_2020_bar.R (the pre-dispatch hook says "
            "the task is not needed; review it, then remove the task or run "
            "`claude-task-runner queue release t1`)"
        )
        assert state.last_turned_back_at == NOW
        assert (state.attempts, state.runs) == (0, [])

    def test_exit_66_without_paths_is_a_loud_hard_failure(
        self, queue_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="claude_task_runner.runner.dispatcher"):
            outcome = _dispatch(queue_dir, "shell:echo 'waiting' >&2; exit 66")
        state = outcome.new_state
        assert state.status == "failed"
        assert state.hold is None
        assert len(state.runs) == 1
        assert state.runs[0].stop_reason == "pre_dispatch_hook_failed"
        assert state.runs[0].error == (
            "pre-dispatch hook exited 66 in breach of its exit-code contract: exit 66 "
            "(blocked on input) named no file: stdout needs one 'BLOCKED_ON: <absolute "
            "path>' line per file it waits for: waiting"
        )
        assert any("broke its exit-code contract" in r.getMessage() for r in caplog.records)

    def test_exit_79_without_a_reason_is_a_hard_failure(self, queue_dir: Path) -> None:
        outcome = _dispatch(queue_dir, "shell:exit 79")
        assert outcome.new_state.status == "failed"
        assert outcome.new_state.runs[0].error == (
            "pre-dispatch hook exited 79 in breach of its exit-code contract: exit 79 (not "
            "needed) without a reason; stdout needs a 'NOT_NEEDED: <why>' line"
        )

    def test_exit_1_after_a_hold_clears_the_hold(self, queue_dir: Path) -> None:
        """A held task an operator force-dispatched whose hook now asks to
        wait carries the wait alone, not the old hold."""
        held = _dispatch(queue_dir, "shell:echo 'NOT_NEEDED: dup'; exit 79").new_state
        outcome = _dispatch(queue_dir, "shell:exit 1", held)
        assert outcome.new_state.hold is None
        assert outcome.new_state.consecutive_hook_deferrals == 1
        assert outcome.new_state.deferral_count == 2

    def test_a_worker_start_clears_every_turn_back_mark(self, queue_dir: Path) -> None:
        """The ``running`` write ends the turn-back streak: the counts, the
        mark the dispatch order reads, and any hold."""
        state = TaskState(
            task_id="t1",
            status="deferred",
            deferral_count=4,
            consecutive_hook_deferrals=3,
            last_turned_back_at=NOW - timedelta(hours=1),
            deferred_reason="pre-dispatch hook deferred (exit 1)",
            next_eligible_at=NOW - timedelta(minutes=1),
        )
        outcome = _dispatch(queue_dir, "shell:exit 0", state, clock=RealClock())
        assert outcome.new_state.status == "completed"
        assert outcome.new_state.consecutive_hook_deferrals == 0
        assert outcome.new_state.deferral_count == 0
        assert outcome.new_state.last_turned_back_at is None
        assert outcome.new_state.hold is None
