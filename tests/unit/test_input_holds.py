"""Input holds: what a file the hook named looked like, and when that changed.

The selector checks every input-held task on every tick, so the check is a
stat per file, with a hash only when the stat moved (ADR-0042). These tests
pin the release on appear, change and disappear, the hold kept through a
touch that leaves the bytes alone, and the degenerate cases: a file that
cannot be read, and a stat that fails for a reason other than a missing
file.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_task_runner.queue.schema import InputFingerprint, TaskHold, TaskState
from claude_task_runner.runner import holds as holds_mod
from claude_task_runner.runner.holds import (
    CTIME_SLACK_NS,
    InputChange,
    fingerprint,
    input_change,
    input_hold,
    input_hold_reason,
    is_held,
    released,
    review_hold,
    review_hold_reason,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a file whatever its mode"
)


def _hold(*paths: Path) -> TaskHold:
    return input_hold(tuple(str(p) for p in paths), "waiting", NOW)


def _set_mtime(path: Path, mtime_ns: int) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


class TestFingerprint:
    def test_absent(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        assert fingerprint(str(path)) == InputFingerprint(path=str(path), exists=False)

    def test_present(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"%PDF-1.7 body")
        _set_mtime(path, 1_700_000_000_123_456_789)
        assert fingerprint(str(path)) == InputFingerprint(
            path=str(path),
            exists=True,
            size=13,
            mtime_ns=1_700_000_000_123_456_789,
            sha256=hashlib.sha256(b"%PDF-1.7 body").hexdigest(),
        )

    def test_a_path_under_a_file_reads_as_absent(self, tmp_path: Path) -> None:
        """``ENOTDIR``: nothing can exist there, like a missing file."""
        (tmp_path / "f").write_text("x")
        path = tmp_path / "f" / "a.pdf"
        assert fingerprint(str(path)) == InputFingerprint(path=str(path), exists=False)

    @needs_permissions
    def test_unreadable_file_has_no_hash_and_says_why(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"secret")
        _set_mtime(path, 1_700_000_000_000_000_000)
        path.chmod(0)
        try:
            fp = fingerprint(str(path))
        finally:
            path.chmod(0o644)
        assert fp == InputFingerprint(
            path=str(path),
            exists=True,
            size=6,
            mtime_ns=1_700_000_000_000_000_000,
            sha256=None,
            error="Permission denied",
        )
        assert [r.getMessage() for r in caplog.records] == [
            f"input hold: cannot read {path} (Permission denied); a change of its size or "
            "time alone releases it"
        ]

    @needs_permissions
    def test_a_stat_that_fails_otherwise_is_recorded_with_its_error(self, tmp_path: Path) -> None:
        locked = tmp_path / "locked"
        locked.mkdir()
        path = locked / "a.pdf"
        path.write_text("x")
        locked.chmod(0)
        try:
            fp = fingerprint(str(path))
        finally:
            locked.chmod(0o755)
        assert fp == InputFingerprint(path=str(path), exists=False, error="Permission denied")


def test_a_path_with_a_nul_byte_is_a_stat_error_not_a_crash() -> None:
    """Only a hand-edited state can hold one (the hook's paths are checked);
    the selector must not stop for every task because of it."""
    hold = TaskHold(
        kind="input",
        since=NOW,
        reason="",
        inputs=[InputFingerprint(path="/q/a\0b.pdf", exists=False)],
    )
    assert fingerprint("/q/a\0b.pdf") == InputFingerprint(
        path="/q/a\0b.pdf", exists=False, error="path contains a NUL byte"
    )
    assert input_change(hold) == InputChange(["/q/a\0b.pdf changed"], None)


def test_a_value_error_other_than_a_nul_byte_keeps_its_own_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a NUL byte gets the fixed label; any other refusal of a stat is
    still one hold's error, in the interpreter's words."""

    def refuse(_path: str) -> os.stat_result:
        raise ValueError("some other refusal")

    monkeypatch.setattr(os, "stat", refuse)

    assert fingerprint("/q/a.pdf") == InputFingerprint(
        path="/q/a.pdf", exists=False, error="some other refusal"
    )


class TestChangedWhileTheHookRan:
    """A file the hook judged, then changed before the runner fingerprinted
    it, must not be recorded as the file the hook saw (ADR-0042)."""

    def _file(self, tmp_path: Path) -> tuple[Path, int]:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"%PDF")
        return path, path.stat().st_ctime_ns

    def test_a_file_older_than_the_hook_by_more_than_the_slack_is_settled(
        self, tmp_path: Path
    ) -> None:
        path, ctime = self._file(tmp_path)
        fp = fingerprint(str(path), changed_since_ns=ctime + CTIME_SLACK_NS + 1)
        assert fp.changed_while_hook_ran is False
        assert input_change(TaskHold(kind="input", since=NOW, reason="", inputs=[fp])) == (
            InputChange([], None)
        )

    @pytest.mark.parametrize("after_ctime_ns", [CTIME_SLACK_NS, 1, 0, -(10**9)])
    def test_a_file_changed_after_the_hook_started_less_the_slack_is_marked(
        self, tmp_path: Path, after_ctime_ns: int
    ) -> None:
        path, ctime = self._file(tmp_path)
        fp = fingerprint(str(path), changed_since_ns=ctime + after_ctime_ns)
        assert fp.changed_while_hook_ran is True
        hold = TaskHold(kind="input", since=NOW, reason="", inputs=[fp])
        assert input_change(hold) == InputChange([f"{path} changed while the hook ran"], None)

    def test_a_file_that_changes_while_it_is_hashed_is_marked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path, ctime = self._file(tmp_path)
        real = holds_mod._sha256

        def write_while_hashing(p: str) -> tuple[str | None, str | None]:
            digest = real(p)
            path.write_bytes(b"%PDF-1.7 longer now")
            return digest

        monkeypatch.setattr(holds_mod, "_sha256", write_while_hashing)
        fp = fingerprint(str(path), changed_since_ns=ctime + 10 * CTIME_SLACK_NS)
        assert (fp.size, fp.changed_while_hook_ran) == (4, True)

    def test_an_absent_file_is_never_marked(self, tmp_path: Path) -> None:
        fp = fingerprint(str(tmp_path / "a.pdf"), changed_since_ns=0)
        assert fp == InputFingerprint(path=str(tmp_path / "a.pdf"), exists=False)

    def test_without_a_start_time_nothing_is_marked(self, tmp_path: Path) -> None:
        path, _ctime = self._file(tmp_path)
        assert fingerprint(str(path)).changed_while_hook_ran is False

    def test_input_hold_passes_the_start_time_on(self, tmp_path: Path) -> None:
        path, ctime = self._file(tmp_path)
        hold = input_hold((str(path),), "", NOW, hook_started_ns=ctime)
        assert [f.changed_while_hook_ran for f in hold.inputs] == [True]
        hold = input_hold((str(path),), "", NOW, hook_started_ns=ctime + 2 * CTIME_SLACK_NS)
        assert [f.changed_while_hook_ran for f in hold.inputs] == [False]


class TestInputChange:
    def test_still_absent_holds(self, tmp_path: Path) -> None:
        assert input_change(_hold(tmp_path / "a.pdf")) == InputChange([], None)

    def test_appearing_releases(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        hold = _hold(path)
        path.write_bytes(b"%PDF")
        assert input_change(hold) == InputChange([f"{path} appeared"], None)

    def test_disappearing_releases(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"<html>stub</html>")
        hold = _hold(path)
        path.unlink()
        assert input_change(hold) == InputChange([f"{path} disappeared"], None)

    def test_unchanged_file_holds_without_hashing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"<html>stub</html>")
        hold = _hold(path)
        hashed: list[str] = []
        monkeypatch.setattr(holds_mod, "_sha256", lambda p: hashed.append(p) or (None, "x"))
        assert input_change(hold) == InputChange([], None)
        assert hashed == []

    def test_new_contents_release(self, tmp_path: Path) -> None:
        """The stub replaced by the real paper: a new size and time."""
        path = tmp_path / "a.pdf"
        path.write_bytes(b"<html>stub</html>")
        _set_mtime(path, 1_700_000_000_000_000_000)
        hold = _hold(path)
        path.write_bytes(b"%PDF-1.7 the real paper")
        _set_mtime(path, 1_700_000_100_000_000_000)
        assert input_change(hold) == InputChange([f"{path} changed"], None)

    def test_new_contents_of_the_same_size_release(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"aaaa")
        _set_mtime(path, 1_700_000_000_000_000_000)
        hold = _hold(path)
        path.write_bytes(b"bbbb")
        _set_mtime(path, 1_700_000_000_000_000_001)
        assert input_change(hold) == InputChange([f"{path} changed"], None)

    def test_a_touch_keeps_the_hold_and_refreshes_the_stat(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"<html>stub</html>")
        _set_mtime(path, 1_700_000_000_000_000_000)
        hold = _hold(path)
        _set_mtime(path, 1_700_000_500_000_000_000)
        change = input_change(hold)
        assert change.changed == []
        assert change.refreshed is not None
        assert change.refreshed.inputs == [
            hold.inputs[0].model_copy(update={"mtime_ns": 1_700_000_500_000_000_000})
        ]
        assert (change.refreshed.kind, change.refreshed.since) == ("input", NOW)
        assert input_change(change.refreshed) == InputChange([], None)

    def test_same_stat_with_new_bytes_is_not_seen(self, tmp_path: Path) -> None:
        """Stat first: a rewrite that keeps size and time to the nanosecond is
        not hashed, so it does not release. Pinned so the cost model stays as
        documented."""
        path = tmp_path / "a.pdf"
        path.write_bytes(b"aaaa")
        _set_mtime(path, 1_700_000_000_000_000_000)
        hold = _hold(path)
        path.write_bytes(b"bbbb")
        _set_mtime(path, 1_700_000_000_000_000_000)
        assert input_change(hold) == InputChange([], None)

    def test_any_one_file_releases_and_each_change_is_named(self, tmp_path: Path) -> None:
        a, b, c = (tmp_path / n for n in ("a.pdf", "b.pdf", "c.pdf"))
        b.write_text("b")
        c.write_text("c")
        hold = _hold(a, b, c)
        a.write_text("a")
        c.unlink()
        assert input_change(hold) == InputChange([f"{a} appeared", f"{c} disappeared"], None)

    @needs_permissions
    def test_unreadable_file_releases_once_its_stat_moves(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"secret")
        _set_mtime(path, 1_700_000_000_000_000_000)
        path.chmod(0)
        try:
            hold = _hold(path)
            assert input_change(hold) == InputChange([], None)
            _set_mtime(path, 1_700_000_000_000_000_001)
            assert input_change(hold) == InputChange([f"{path} changed"], None)
        finally:
            path.chmod(0o644)

    @needs_permissions
    def test_a_file_that_becomes_unreadable_with_a_new_stat_releases(self, tmp_path: Path) -> None:
        path = tmp_path / "a.pdf"
        path.write_bytes(b"one")
        _set_mtime(path, 1_700_000_000_000_000_000)
        hold = _hold(path)
        path.write_bytes(b"two!")
        path.chmod(0)
        try:
            assert input_change(hold) == InputChange([f"{path} changed"], None)
        finally:
            path.chmod(0o644)

    @needs_permissions
    def test_a_stat_error_that_clears_releases(self, tmp_path: Path) -> None:
        locked = tmp_path / "locked"
        locked.mkdir()
        path = locked / "a.pdf"
        locked.chmod(0)
        try:
            hold = _hold(path)
            assert input_change(hold) == InputChange([], None)
        finally:
            locked.chmod(0o755)
        assert input_change(hold) == InputChange([f"{path} changed"], None)


class TestReasonsAndRelease:
    def test_input_hold_reason(self, tmp_path: Path) -> None:
        hold = input_hold(("/q/a.pdf", "/q/b.pdf"), "  DEFERRED: t awaits a.pdf\n", NOW)
        assert hold.reason == "DEFERRED: t awaits a.pdf"
        assert input_hold_reason(hold) == (
            "input hold: waiting for a change to /q/a.pdf, /q/b.pdf: DEFERRED: t awaits a.pdf"
        )
        assert input_hold_reason(input_hold(("/q/a.pdf",), "", NOW)) == (
            "input hold: waiting for a change to /q/a.pdf"
        )

    def test_review_hold_reason(self) -> None:
        assert review_hold_reason(review_hold("dup", NOW), "t9") == (
            "review hold: dup (the pre-dispatch hook says the task is not needed; review it, "
            "then remove the task or run `claude-task-runner queue release t9`)"
        )

    def test_is_held_needs_deferred_and_a_hold(self) -> None:
        hold = review_hold("dup", NOW)
        assert is_held(TaskState(task_id="t", status="deferred", hold=hold))
        assert not is_held(TaskState(task_id="t", status="pending", hold=hold))
        assert not is_held(TaskState(task_id="t", status="deferred"))
        assert not is_held(None)

    def test_release_keeps_the_turn_back_marks(self) -> None:
        state = TaskState(
            task_id="t",
            status="deferred",
            hold=review_hold("dup", NOW),
            deferred_reason="review hold: dup",
            deferral_count=3,
            consecutive_hook_deferrals=2,
            last_turned_back_at=NOW,
        )
        assert released(state) == TaskState(
            task_id="t",
            status="pending",
            deferral_count=3,
            consecutive_hook_deferrals=2,
            last_turned_back_at=NOW,
        )


class TestHoldSchema:
    def test_an_input_hold_names_a_file(self) -> None:
        with pytest.raises(ValueError, match="an input hold names at least one file"):
            TaskHold(kind="input", since=NOW, reason="x")

    def test_a_review_hold_names_none(self) -> None:
        with pytest.raises(ValueError, match="a review hold takes no 'inputs'"):
            TaskHold(
                kind="review",
                since=NOW,
                reason="x",
                inputs=[InputFingerprint(path="/q/a", exists=False)],
            )

    def test_a_state_without_the_new_fields_loads(self) -> None:
        """State YAMLs written before ADR-0042 have none of its fields."""
        state = TaskState.model_validate({"task_id": "t", "status": "deferred"})
        assert (state.hold, state.last_turned_back_at, state.consecutive_hook_deferrals) == (
            None,
            None,
            0,
        )
