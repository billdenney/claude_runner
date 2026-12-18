"""A file the runner replaces whole gets the mode a plain ``open(path, "w")`` gives.

An agy worker runs as another Linux user and shares the queue through default ACLs. A
``mkstemp`` file is ``0o600``, so its ACL mask is ``---`` and the other user cannot read
it, and ``os.replace`` keeps that mode: the runner could not read a worker's sidecar
question, nor the worker the runner's answer. These tests compare every writer with a
plain ``open`` in the same directory, through the kernel, with and without a default
ACL, and fail on any new ``mkstemp`` or ``NamedTemporaryFile`` in ``src``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_task_runner import atomic_file
from claude_task_runner.cron import backoff, registry
from claude_task_runner.queue import sidecar, store
from claude_task_runner.queue.schema import Task, TaskState
from claude_task_runner.runner import dispatcher, force_dispatch
from claude_task_runner.supervisor import persistence

from ._sidecar_files import make_response

SRC = Path(__file__).resolve().parents[2] / "src" / "claude_task_runner"
SKILL = SRC / "skills" / "agent-stop-and-ask" / "SKILL.md"
WHEN = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
OTHER_USER = "nobody"
"""A user other than the test's, named in the default ACL; it exists on every Linux."""


@pytest.fixture
def umask_027() -> Iterator[None]:
    """The process umask set to ``027`` for the test (a plain file is then ``0o640``)."""
    old = os.umask(0o027)
    try:
        yield
    finally:
        os.umask(old)


def _acl_dir(path: Path) -> Path:
    """``path``, made with a default ACL that gives :data:`OTHER_USER` read and write,
    as the operator shares a queue with an agy worker's user."""
    if shutil.which("setfacl") is None or shutil.which("getfacl") is None:
        pytest.skip("setfacl/getfacl are not installed")
    path.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(
        ["setfacl", "-m", f"d:u:{OTHER_USER}:rwX,d:g::rX,d:o::-", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        pytest.skip(f"this filesystem takes no ACLs: {done.stderr.strip()}")
    return path


def _access(path: Path) -> tuple[str, str]:
    """``path``'s mode string and its ACL as ``getfacl`` prints it, without the name."""
    acl = subprocess.run(
        ["getfacl", "--omit-header", "--numeric", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return stat.filemode(path.stat().st_mode), acl


def _plain_open(directory: Path) -> tuple[str, str]:
    """What a plain ``open(..., "w")`` gives a new file in ``directory``."""
    probe = directory / "plain-open-probe"
    with open(probe, "w", encoding="utf-8") as out:
        out.write("x")
    try:
        return _access(probe)
    finally:
        probe.unlink()


def _write_text(path: Path) -> Path:
    atomic_file.write_atomic(path, lambda out: out.write("hello\n"))
    return path


class TestTheHelper:
    def test_an_ordinary_directory_gives_the_umask_mode(
        self, tmp_path: Path, umask_027: None
    ) -> None:
        path = _write_text(tmp_path / "f.json")
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
        assert path.read_text() == "hello\n"

    def test_it_matches_a_plain_open_in_an_ordinary_directory(
        self, tmp_path: Path, umask_027: None
    ) -> None:
        assert _access(_write_text(tmp_path / "f.json"))[0] == _plain_open(tmp_path)[0]

    def test_a_default_acl_governs_as_for_a_plain_open(
        self, tmp_path: Path, umask_027: None
    ) -> None:
        shared = _acl_dir(tmp_path / "shared")
        path = _write_text(shared / "f.json")
        mode, acl = _access(path)
        assert (mode, acl) == _plain_open(shared)
        uid = subprocess.run(["id", "-u", OTHER_USER], capture_output=True, text=True, check=True)
        assert f"user:{uid.stdout.strip()}:rwx\t#effective:rw-\n" in acl
        assert "mask::rw-\n" in acl

    def test_an_existing_file_is_replaced_and_no_temporary_file_is_left(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "f.json"
        path.write_text("old\n")
        _write_text(path)
        assert path.read_text() == "hello\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["f.json"]

    def test_a_write_that_fails_leaves_the_file_and_no_temporary_file(self, tmp_path: Path) -> None:
        path = tmp_path / "f.json"
        path.write_text("old\n")

        def fail(out: object) -> None:
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            atomic_file.write_atomic(path, fail)
        assert path.read_text() == "old\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["f.json"]

    def test_a_rename_that_fails_leaves_no_temporary_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_args: object) -> None:
            raise PermissionError("no")

        monkeypatch.setattr(atomic_file.os, "replace", refuse)
        with pytest.raises(PermissionError):
            _write_text(tmp_path / "f.json")
        assert list(tmp_path.iterdir()) == []

    def test_a_taken_temporary_name_is_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".g.json.aaaaaaaa.tmp").write_text("someone else's")
        tokens = iter(["aaaaaaaa", "bbbbbbbb"])
        monkeypatch.setattr(atomic_file.secrets, "token_hex", lambda _n: next(tokens))
        with atomic_file.temp_file_beside(tmp_path / "g.json") as tmp:
            tmp.write("x")
        assert Path(tmp.name).name == ".g.json.bbbbbbbb.tmp"


def _queue(tmp_path: Path) -> Path:
    qd = tmp_path / "q"
    store.queue_runtime_dir(qd)
    store.todo_dir(qd)
    return qd


def _state(directory: Path) -> Path:
    path = directory / "t1.yaml"
    store.write_state_atomic(TaskState(task_id="t1"), path)
    return path


def _task(directory: Path) -> Path:
    path = directory / "t1.yaml"
    store.write_task_atomic(Task(id="t1", title="t", prompt="p"), path)
    return path


def _json(directory: Path) -> Path:
    path = directory / "f.json"
    store.write_json_atomic(path, {"a": 1})
    return path


def _response(directory: Path) -> Path:
    return sidecar.write_response(directory, make_response("t1"))


def _worker_identity(directory: Path) -> Path:
    path = directory / "worker.json"
    real = dispatcher._process_identity
    dispatcher._process_identity = lambda _pid: ("boot", 1)  # type: ignore[assignment]
    try:
        dispatcher.write_worker_identity(path, os.getpid())
    finally:
        dispatcher._process_identity = real  # type: ignore[assignment]
    return path


def _force_request(directory: Path) -> Path:
    return force_dispatch.write_request(directory, "t1", requested_at=WHEN)


def _force_request_exclusive(directory: Path) -> Path:
    return force_dispatch.write_request(directory, "t1", requested_at=WHEN, exclusive=True)


def _watchdog(directory: Path) -> Path:
    path = directory / "watchdog.json"
    backoff.write_state_atomic(backoff.WatchdogState(), path)
    return path


def _snapshot(directory: Path) -> Path:
    path = directory / "supervisor.json"
    persistence.write_atomic(persistence.initial_snapshot(since=WHEN), path)
    return path


WRITERS: dict[str, Callable[[Path], Path]] = {
    "queue.store.write_state_atomic": _state,
    "queue.store.write_task_atomic": _task,
    "queue.store.write_json_atomic": _json,
    "queue.sidecar.write_response": _response,
    "runner.dispatcher.write_worker_identity": _worker_identity,
    "runner.force_dispatch.write_request": _force_request,
    "runner.force_dispatch.write_request(exclusive)": _force_request_exclusive,
    "cron.backoff.write_state_atomic": _watchdog,
    "supervisor.persistence.write_atomic": _snapshot,
}
"""Every writer of a file replaced whole, each writing into the directory it is given
(a queue directory for those that write under one)."""


def _target(name: str, tmp_path: Path, directory: Path) -> Path:
    """Where ``name`` writes, for a writer that writes under a queue directory."""
    if name in {"queue.sidecar.write_response"} or name.startswith("runner.force_dispatch"):
        qd = directory / "q"
        qd.mkdir(exist_ok=True)
        store.queue_runtime_dir(qd)
        return qd
    return directory


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_every_writer_gives_its_file_the_plain_open_mode_under_a_default_acl(
    name: str, tmp_path: Path, umask_027: None
) -> None:
    shared = _acl_dir(tmp_path / "shared")
    written = WRITERS[name](_target(name, tmp_path, shared))
    assert _access(written) == _plain_open(written.parent)


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_every_writer_gives_its_file_the_umask_mode(
    name: str, tmp_path: Path, umask_027: None
) -> None:
    written = WRITERS[name](_target(name, tmp_path, tmp_path))
    assert stat.S_IMODE(written.stat().st_mode) == 0o640


def test_the_registry_gives_its_file_the_umask_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, umask_027: None
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    queue = tmp_path / "queue"
    queue.mkdir()
    registry.register_queue(queue)
    assert stat.S_IMODE(registry.queues_registry_path().stat().st_mode) == 0o640


def _skill_snippet() -> str:
    """The Python block of the skill's "Write the request atomically" step."""
    text = SKILL.read_text(encoding="utf-8")
    section = text[text.index("### 4. Write the request atomically") :]
    match = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert match is not None
    return match.group(1)


def test_the_skill_snippet_writes_a_request_the_operator_can_read(
    tmp_path: Path, umask_027: None
) -> None:
    """An agy worker writes its question with the skill's code, as its own user; the
    operator reads it through the directory's default ACL."""
    shared = _acl_dir(tmp_path / "sidecar")
    payload = {"task_id": "t1", "sequence": 1}
    exec(_skill_snippet(), {"sidecar_dir": shared, "sequence": 1, "payload": payload})
    written = shared / "request-001.json"
    assert json.loads(written.read_text()) == payload
    assert _access(written) == _plain_open(shared)
    assert sorted(p.name for p in shared.iterdir()) == ["request-001.json"]


_TEMPFILE_CALL = re.compile(r"\b(NamedTemporaryFile|mkstemp)\s*\(")


def test_no_writer_in_src_makes_a_private_temporary_file() -> None:
    """``mkstemp`` and ``NamedTemporaryFile`` make ``0o600`` files; a file meant to be
    replaced whole goes through :mod:`claude_task_runner.atomic_file` instead. The
    skill an agent follows counts too."""
    found = [
        f"{path.relative_to(SRC)}:{number}: {line.strip()}"
        for path in sorted(SRC.rglob("*"))
        if path.suffix in {".py", ".md", ".sh"}
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _TEMPFILE_CALL.search(line)
    ]
    assert found == []
