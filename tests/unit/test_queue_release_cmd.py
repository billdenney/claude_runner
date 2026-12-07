"""``claude-task-runner queue release``: the only way out of a review hold.

It releases a hold the pre-dispatch hook asked for (ADR-0042), input or
review, back to ``pending`` with the turn-back marks kept, and refuses
loudly (exit 1) for a task that has no state, a state that does not load,
or no such hold.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from claude_task_runner.queue.schema import TaskState
from claude_task_runner.queue.store import (
    load_state,
    queue_runtime_dir,
    state_path_for,
    todo_dir,
    write_state_atomic,
)
from claude_task_runner.runner.holds import input_hold, review_hold

from ._concurrency_fixtures import invoke_cli

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


@pytest.fixture
def queue(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    qd.mkdir()
    queue_runtime_dir(qd)
    todo_dir(qd)
    return qd


def _write(qd: Path, state: TaskState) -> None:
    write_state_atomic(state, state_path_for(qd, state.task_id))


def _release(qd: Path, task_id: str, *extra: str) -> tuple[int, str]:
    result = invoke_cli(["queue", "release", task_id, "--queue", str(qd), *extra])
    return result.exit_code, result.stdout


@pytest.mark.parametrize("kind", ["input", "review"])
def test_releases_a_hold_to_pending(queue: Path, kind: str) -> None:
    hold = input_hold(("/q/a.pdf",), "awaits", NOW) if kind == "input" else review_hold("dup", NOW)
    _write(
        queue,
        TaskState(
            task_id="t",
            status="deferred",
            hold=hold,
            deferred_reason=f"{kind} hold: x",
            deferral_count=2,
            consecutive_hook_deferrals=1,
            last_turned_back_at=NOW - timedelta(hours=1),
        ),
    )
    code, out = _release(queue, "t", "--json")
    assert code == 0
    assert json.loads(out) == {"ok": True, "task_id": "t", "released": kind}
    assert load_state(state_path_for(queue, "t")) == TaskState(
        task_id="t",
        status="pending",
        deferral_count=2,
        consecutive_hook_deferrals=1,
        last_turned_back_at=NOW - timedelta(hours=1),
    )


def test_text_output(queue: Path) -> None:
    _write(queue, TaskState(task_id="t", status="deferred", hold=review_hold("dup", NOW)))
    code, out = _release(queue, "t")
    assert code == 0
    assert " ".join(out.split()) == (
        "released the review hold of task t: it is pending again, and the pre-dispatch "
        "hook runs at its next dispatch."
    )


def test_no_state_is_refused(queue: Path) -> None:
    code, out = _release(queue, "nope", "--json")
    assert code == 1
    assert json.loads(out) == {
        "ok": False,
        "error": (
            f"no state for task 'nope' ({state_path_for(queue, 'nope')}), so there is no "
            "hold to release"
        ),
    }


def test_a_state_that_does_not_load_is_refused(queue: Path) -> None:
    state_path_for(queue, "t").write_text("not: [yaml", encoding="utf-8")
    code, out = _release(queue, "t", "--json")
    assert code == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"].startswith("cannot read the state of task 't': ")


@pytest.mark.parametrize(
    ("state", "said"),
    [
        (TaskState(task_id="t", status="pending"), "status pending, reason: none"),
        (
            TaskState(
                task_id="t",
                status="deferred",
                deferred_reason="pre-dispatch hook deferred (exit 1): waiting",
                next_eligible_at=NOW,
            ),
            "status deferred, reason: pre-dispatch hook deferred (exit 1): waiting",
        ),
        (
            TaskState(task_id="t", status="running", hold=review_hold("dup", NOW)),
            "status running, reason: none",
        ),
    ],
)
def test_a_task_not_on_a_hook_hold_is_refused_and_left_alone(
    queue: Path, state: TaskState, said: str
) -> None:
    _write(queue, state)
    raw = state_path_for(queue, "t").read_bytes()
    code, out = _release(queue, "t", "--json")
    assert code == 1
    assert json.loads(out) == {
        "ok": False,
        "error": (
            f"task 't' is not on a hold the pre-dispatch hook asked for ({said}); nothing released"
        ),
    }
    assert state_path_for(queue, "t").read_bytes() == raw


def test_a_missing_queue_exits_2(tmp_path: Path) -> None:
    code, _out = _release(tmp_path / "absent", "t")
    assert code == 2
