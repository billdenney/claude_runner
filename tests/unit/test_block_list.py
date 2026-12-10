"""``runner.block_list``: the task ids the dispatch block-list blocks
(ADR-0029), read the same way by the selector and the terminal-close gate
(ADR-0033), and the locked append of a row to it (ADR-0043)."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_task_runner.filelock import LockTimeout
from claude_task_runner.runner import terminal_gate
from claude_task_runner.runner.block_list import (
    BLOCK_LOCK_WAIT_S,
    append_block_row,
    block_lock_path,
    blocked_task_ids,
)

BLOCK_FILE = "needs_acquisition.jsonl"
LOGGER = "claude_task_runner.runner.block_list"


def _block(task: str, **extra: object) -> bytes:
    return json.dumps({"task": task, "block_dispatch": True, **extra}).encode()


def _write(queue_dir: Path, *rows: bytes) -> Path:
    path = queue_dir / BLOCK_FILE
    path.write_bytes(b"\n".join(rows) + b"\n")
    return path


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


def test_off_when_unset(tmp_path: Path) -> None:
    """No configured block file: the feature is off, whatever is on disk."""
    _write(tmp_path, _block("t1"))
    assert blocked_task_ids(tmp_path, None) == set()
    assert blocked_task_ids(tmp_path, "") == set()


def test_a_missing_file_blocks_nothing(tmp_path: Path) -> None:
    assert blocked_task_ids(tmp_path, BLOCK_FILE) == set()


def test_a_path_no_file_can_have_blocks_nothing(tmp_path: Path) -> None:
    """A NUL byte in the configured path reads as an unreadable file."""
    assert blocked_task_ids(tmp_path, "needs\x00acquisition.jsonl") == set()


def test_only_flagged_task_rows_block(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Of a mixed block-list, only object rows with ``block_dispatch`` true
    and a non-empty string ``task`` block. An explicit ``false``, an index
    row, a ``target_path`` row, a flagged row with no ``task`` and a blank
    line are passed over without a word; a line that is not JSON with a
    WARNING."""
    path = _write(
        tmp_path,
        _block("211-goulooze", needed="suppl"),
        _block("400-metrum"),
        json.dumps({"task": "999-cleared", "block_dispatch": False}).encode(),
        json.dumps({"title": "some paper", "status": "INDEX_NEEDS_ACQUISITION"}).encode(),
        json.dumps({"target_path": "papers/PMID_X/PMID_X.pdf"}).encode(),
        json.dumps({"block_dispatch": True}).encode(),
        b"not valid json at all",
        b"",
    )

    with caplog.at_level("WARNING", logger=LOGGER):
        assert blocked_task_ids(tmp_path, BLOCK_FILE) == {"211-goulooze", "400-metrum"}

    assert _warnings(caplog) == [
        f"dispatch block-list {path} line 7 is not JSON "
        "(Expecting value: line 1 column 1 (char 0)); it blocks nothing"
    ]


def test_a_byte_that_is_not_utf8_reads_as_a_replacement_character(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """In a note the row still blocks; in the task id it blocks no real
    task; in the JSON's structure the line is not JSON, and the WARNING
    names its line. The rows around them still count."""
    path = _write(
        tmp_path,
        _block("in-a-note", note="x").replace(b'"x"', b'"a\xffb"'),
        _block("in-the-id").replace(b"in-the-id", b"in-the\xff-id"),
        _block("in-the-structure").replace(b'"block_dispatch":', b'"block_dispatch"\xff:'),
        _block("after"),
    )

    with caplog.at_level("WARNING", logger=LOGGER):
        blocked = blocked_task_ids(tmp_path, BLOCK_FILE)

    assert blocked == {"in-a-note", "in-the�-id", "after"}
    [warning] = _warnings(caplog)
    assert warning.startswith(f"dispatch block-list {path} line 3 is not JSON (")


def test_a_line_is_warned_about_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The selector reads the file on every tick; a damaged line is named
    once. Changed, it is a new line, named again."""
    path = tmp_path / BLOCK_FILE
    path.write_text("{not json\n", encoding="utf-8")

    with caplog.at_level("WARNING", logger=LOGGER):
        blocked_task_ids(tmp_path, BLOCK_FILE)
        blocked_task_ids(tmp_path, BLOCK_FILE)
        path.write_text("{still not json\n", encoding="utf-8")
        blocked_task_ids(tmp_path, BLOCK_FILE)

    assert [w.split(" (")[0] for w in _warnings(caplog)] == [
        f"dispatch block-list {path} line 1 is not JSON",
        f"dispatch block-list {path} line 1 is not JSON",
    ]


def test_a_byte_order_mark_does_not_drop_the_first_row(tmp_path: Path) -> None:
    (tmp_path / BLOCK_FILE).write_bytes(b"\xef\xbb\xbf" + _block("first") + b"\n")
    assert blocked_task_ids(tmp_path, BLOCK_FILE) == {"first"}


def test_the_terminal_gate_reads_what_the_selector_reads(tmp_path: Path) -> None:
    """already_gated agrees with blocked_task_ids for every id, damaged rows
    included."""
    _write(
        tmp_path,
        _block("blocked"),
        json.dumps({"task": "cleared", "block_dispatch": False}).encode(),
        b"\xff{}",
        _block("damaged").replace(b"damaged", b"dam\xffaged"),
    )
    blocked = blocked_task_ids(tmp_path, BLOCK_FILE)

    for task_id in ("blocked", "cleared", "damaged", "dam�aged", "absent"):
        assert terminal_gate.already_gated(tmp_path, BLOCK_FILE, task_id) is (task_id in blocked)


def test_a_task_id_row_blocks_like_a_task_row(tmp_path: Path) -> None:
    """The queue's own gate reads ``task_id`` as well as ``task``
    (``acquisition_gate.blocks_task``); a row with both blocks both ids. A
    ``task_id`` that is empty, not a string, or on a row that is not flagged
    with JSON true blocks nothing."""
    _write(
        tmp_path,
        json.dumps({"task_id": "by-task-id", "block_dispatch": True}).encode(),
        json.dumps({"task": "by-task", "task_id": "by-both", "block_dispatch": True}).encode(),
        json.dumps({"task_id": "", "block_dispatch": True}).encode(),
        json.dumps({"task_id": 7, "block_dispatch": True}).encode(),
        json.dumps({"task_id": "unflagged", "block_dispatch": False}).encode(),
        json.dumps({"task_id": "string-true", "block_dispatch": "true"}).encode(),
        json.dumps({"task_id": "no-flag"}).encode(),
    )
    assert blocked_task_ids(tmp_path, BLOCK_FILE) == {"by-task-id", "by-task", "by-both"}


def test_the_gate_sees_a_task_id_row_as_a_gate(tmp_path: Path) -> None:
    _write(tmp_path, json.dumps({"task_id": "gated", "block_dispatch": True}).encode())
    assert terminal_gate.already_gated(tmp_path, BLOCK_FILE, "gated")
    assert not terminal_gate.already_gated(tmp_path, BLOCK_FILE, "other")


def test_a_row_cut_off_mid_append_blocks_nothing_and_is_read_whole_next_time(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The read takes no lock, so it may see an append part-written. A cut-off
    object is never JSON: that line blocks nothing, with a WARNING, the rows
    before it still count, and the whole row blocks on the next read."""
    whole = _block("cut", note="x" * 40)
    path = _write(tmp_path, _block("before"))
    with path.open("ab") as fh:
        fh.write(whole[:30])

    with caplog.at_level("WARNING", logger=LOGGER):
        assert blocked_task_ids(tmp_path, BLOCK_FILE) == {"before"}
    [warning] = _warnings(caplog)
    assert warning.startswith(f"dispatch block-list {path} line 2 is not JSON (")

    with path.open("ab") as fh:
        fh.write(whole[30:] + b"\n")
    assert blocked_task_ids(tmp_path, BLOCK_FILE) == {"before", "cut"}


# --- append_block_row: the append, under the register's lock (ADR-0043) -------


def _lines(queue_dir: Path) -> list[str]:
    return (queue_dir / BLOCK_FILE).read_text(encoding="utf-8").split("\n")


def test_the_lock_file_is_the_block_files_name_plus_lock(tmp_path: Path) -> None:
    assert block_lock_path(tmp_path / BLOCK_FILE) == tmp_path / (BLOCK_FILE + ".lock")


def test_an_appended_row_is_one_line_and_leaves_the_lock_file_behind(tmp_path: Path) -> None:
    path = _write(tmp_path, _block("first"))
    append_block_row(tmp_path, BLOCK_FILE, {"task": "second", "block_dispatch": True, "n": "é"})
    assert _lines(tmp_path) == [
        json.dumps({"task": "first", "block_dispatch": True}),
        json.dumps({"task": "second", "block_dispatch": True, "n": "é"}),
        "",
    ]
    assert blocked_task_ids(tmp_path, BLOCK_FILE) == {"first", "second"}
    assert block_lock_path(path).exists(), (
        "the lock file is never deleted: a lock on a gone file is none"
    )


def test_a_missing_register_is_created_by_the_first_append(tmp_path: Path) -> None:
    append_block_row(tmp_path, BLOCK_FILE, {"task": "t", "block_dispatch": True})
    assert (tmp_path / BLOCK_FILE).read_text(encoding="utf-8") == (
        json.dumps({"task": "t", "block_dispatch": True}) + "\n"
    )


def test_a_register_without_a_final_newline_does_not_get_two_rows_on_a_line(
    tmp_path: Path,
) -> None:
    """Two rows run together on a line is a line the queue's readers refuse."""
    path = tmp_path / BLOCK_FILE
    path.write_bytes(_block("first"))
    append_block_row(tmp_path, BLOCK_FILE, {"task": "second", "block_dispatch": True})
    assert [json.loads(line)["task"] for line in _lines(tmp_path) if line] == ["first", "second"]


def test_an_empty_register_gets_no_leading_blank_line(tmp_path: Path) -> None:
    (tmp_path / BLOCK_FILE).write_bytes(b"")
    append_block_row(tmp_path, BLOCK_FILE, {"task": "t", "block_dispatch": True})
    assert _lines(tmp_path)[0] == json.dumps({"task": "t", "block_dispatch": True})


def test_a_missing_queue_directory_is_an_os_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        append_block_row(tmp_path / "gone", BLOCK_FILE, {"task": "t", "block_dispatch": True})


# The queue's writers (_scripts/acquisition_register.py, update_rows) hold an
# flock on `<register>.lock` while they read the register, change rows and
# os.replace it with a temp file. This child does that, slowly, so that a write
# made meanwhile falls in its window.
_REWRITER = textwrap.dedent(
    """
    import fcntl, json, os, sys, time
    register, hold = sys.argv[1], float(sys.argv[2])
    fd = os.open(register + ".lock", os.O_RDWR | os.O_CREAT, 0o664)
    if sys.argv[3] == "locked":
        fcntl.flock(fd, fcntl.LOCK_EX)
    with open(register, "rb") as fh:
        rows = [json.loads(line) for line in fh.read().splitlines() if line.strip()]
    print("read", flush=True)
    time.sleep(hold)
    for row in rows:
        row["reviewed"] = True
    tmp = register + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("".join(json.dumps(row) + "\\n" for row in rows))
    os.replace(tmp, register)
    """
)


@contextlib.contextmanager
def _rewriting(
    queue_dir: Path, hold_s: float, *, locked: bool, finish: bool = True
) -> Iterator[None]:
    """A child process is rewriting the register for ``hold_s`` seconds, from
    its re-read to its replace, holding the lock when ``locked``. At the end of
    the block it is waited for, so the rewrite is complete (``finish``), or
    killed, with the register as the block left it."""
    args = [
        sys.executable,
        "-I",
        "-c",
        _REWRITER,
        str(queue_dir / BLOCK_FILE),
        str(hold_s),
        "locked" if locked else "unlocked",
    ]
    with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as child:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "read"
        try:
            yield
        finally:
            if finish:
                assert child.wait(30) == 0
            else:
                child.kill()


def _tasks(queue_dir: Path) -> list[str]:
    return [json.loads(line)["task"] for line in _lines(queue_dir) if line]


def test_the_simulated_rewrite_loses_an_unlocked_append(tmp_path: Path) -> None:
    """The control for the test below: an append that does not take the lock
    lands in the rewrite's window and is gone once the rewrite replaces the file,
    so the rewrite is a faithful reproduction of the loss."""
    _write(tmp_path, _block("old"))
    with (
        _rewriting(tmp_path, 0.5, locked=False),
        (tmp_path / BLOCK_FILE).open("a", encoding="utf-8") as fh,
    ):
        fh.write(json.dumps({"task": "lost", "block_dispatch": True}) + "\n")
    assert _tasks(tmp_path) == ["old"]


def test_an_append_made_during_a_rewrite_waits_for_it_and_is_kept(tmp_path: Path) -> None:
    _write(tmp_path, _block("old"))
    with _rewriting(tmp_path, 0.5, locked=True):
        started = time.monotonic()
        append_block_row(tmp_path, BLOCK_FILE, {"task": "kept", "block_dispatch": True})
        waited = time.monotonic() - started
    assert waited > 0.3, "the append went ahead without waiting for the lock"
    assert _tasks(tmp_path) == ["old", "kept"]
    assert json.loads(_lines(tmp_path)[0])["reviewed"] is True, "the rewrite itself was kept"


def test_appends_made_together_with_a_rewrite_are_all_kept(tmp_path: Path) -> None:
    _write(tmp_path, _block("old"))
    errors: list[BaseException] = []

    def append(n: int) -> None:
        try:
            append_block_row(tmp_path, BLOCK_FILE, {"task": f"new-{n}", "block_dispatch": True})
        except Exception as exc:
            errors.append(exc)

    with _rewriting(tmp_path, 0.4, locked=True):
        threads = [threading.Thread(target=append, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    assert errors == []
    assert sorted(_tasks(tmp_path)) == sorted(["old", *(f"new-{n}" for n in range(8))])


def test_a_lock_held_past_the_wait_raises_and_writes_nothing(tmp_path: Path) -> None:
    before = _write(tmp_path, _block("old")).read_bytes()
    with _rewriting(tmp_path, 60.0, locked=True, finish=False):
        started = time.monotonic()
        with pytest.raises(LockTimeout) as excinfo:
            append_block_row(
                tmp_path, BLOCK_FILE, {"task": "x", "block_dispatch": True}, wait_s=0.3
            )
        assert time.monotonic() - started >= 0.3
        assert (tmp_path / BLOCK_FILE).read_bytes() == before, "the register was written unlocked"
    lock = block_lock_path(tmp_path / BLOCK_FILE)
    assert str(excinfo.value) == f"{lock} still held after 0.3s"


def test_the_default_wait_is_thirty_seconds() -> None:
    """The queue's own writers wait this long for the lock (ADR-0043)."""
    assert BLOCK_LOCK_WAIT_S == 30.0
