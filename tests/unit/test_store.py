"""Tests for queue/store.py — atomic YAML I/O for tasks and state."""

from __future__ import annotations

import codecs
import errno
import inspect
import io
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from claude_task_runner.queue import store as store_mod
from claude_task_runner.queue.schema import (
    CURRENT_SCHEMA_VERSION,
    InputFingerprint,
    ProviderRefusal,
    ReadinessRequirement,
    RunRecord,
    Task,
    TaskHold,
    TaskState,
    TokenUsage,
)
from claude_task_runner.queue.store import (
    MAX_YAML_BYTES,
    MAX_YAML_DEPTH,
    QueueIOError,
    QueueSchemaError,
    _load_yaml,
    _yaml_loader,
    iter_pending_tasks,
    iter_state_files,
    list_pending_tasks,
    list_state_files,
    load_state,
    load_task,
    queue_runtime_dir,
    require_queue_dir,
    runtime_path,
    state_file_path,
    state_path_for,
    task_path_for,
    todo_dir,
    write_state_atomic,
    write_task_atomic,
)

from ._atomic_write import assert_a_rewrite_replaces_the_file
from ._deep_nesting import LIBYAML_MAX_NESTING, deep_nesting_error
from ._digit_limit import PAST_DIGIT_LIMIT, digit_limit_error

QUEUE_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "queue"

FIXTURE_LOADERS: dict[str, Callable[[Path], BaseModel]] = {
    "tasks/minimal.yaml": load_task,
    "tasks/hand_authored.yaml": load_task,
    "tasks/runner_written.yaml": load_task,
    "states/pending_minimal.yaml": load_state,
    "states/hand_edited.yaml": load_state,
    "states/runner_written.yaml": load_state,
}
"""Every file under ``tests/fixtures/queue/`` and the loader it is read with."""

BYTE_VARIANTS: dict[str, Callable[[bytes], bytes]] = {
    "as-is": lambda b: b,
    "crlf": lambda b: b.replace(b"\n", b"\r\n"),
    "utf8-bom": lambda b: codecs.BOM_UTF8 + b,
    "utf16le-bom": lambda b: codecs.BOM_UTF16_LE + b.decode("utf-8").encode("utf-16-le"),
}
"""Forms an operator's editor may save a queue YAML in. Both loaders read
the file as bytes and detect the encoding themselves."""

requires_libyaml = pytest.mark.skipif(
    not yaml.__with_libyaml__, reason="PyYAML was built without LibYAML"
)


@pytest.fixture
def queue_dir(tmp_path: Path) -> Path:
    qd = tmp_path / "myqueue"
    qd.mkdir()
    return qd


@pytest.fixture
def loaders_used(monkeypatch: pytest.MonkeyPatch) -> list[type]:
    """Record the ``Loader`` class of every ``yaml.load`` call."""
    used: list[type] = []
    real_load = yaml.load

    def spy(stream: Any, Loader: type) -> Any:
        used.append(Loader)
        return real_load(stream, Loader=Loader)

    monkeypatch.setattr(yaml, "load", spy)
    return used


_CHILD_LOAD_TASK = """
import sys
from pathlib import Path

if sys.argv[2] == "pure-python":
    # What a PyYAML built without LibYAML looks like: yaml imports, but
    # yaml.cyaml cannot, so there is no CSafeLoader at all.
    sys.modules["yaml._yaml"] = None

import yaml

assert yaml.__with_libyaml__ is (sys.argv[2] == "libyaml"), yaml.__with_libyaml__

from claude_task_runner.queue.store import QueueSchemaError, load_task

try:
    print(load_task(Path(sys.argv[1])).model_dump_json())
except QueueSchemaError as exc:
    print(exc)
"""


def _load_task_in_child(path: Path, backend: str) -> str:
    """``load_task(path)`` in a fresh interpreter whose PyYAML looks the
    way ``backend`` names, so even an import-time failure is caught, and a
    crash fails the test instead of killing pytest. Returns the Task as
    JSON, or the QueueSchemaError's message."""
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_LOAD_TASK, str(path), backend],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"child exited {proc.returncode}: {proc.stderr[-2000:]}"
    return proc.stdout


def _task_nested(depth: int) -> str:
    """A task YAML whose deepest node sits exactly ``depth`` levels down.

    The root mapping is level 1, the ``tags`` list is level 2, each further
    ``[`` adds a level, and the ``x`` scalar is the deepest node.
    """
    brackets = depth - 2
    return f"id: x\ntitle: T\nprompt: P\ntags: {'[' * brackets}x{']' * brackets}\n"


class TestRuntimeDir:
    def test_creates_runtime_subdirs(self, queue_dir: Path) -> None:
        runtime = queue_runtime_dir(queue_dir)
        assert runtime.is_dir()
        assert (runtime / "state").is_dir()
        assert (runtime / "sidecar").is_dir()
        assert (runtime / "logs").is_dir()

    def test_idempotent(self, queue_dir: Path) -> None:
        first = queue_runtime_dir(queue_dir)
        second = queue_runtime_dir(queue_dir)
        assert first == second


class TestRoundTrip:
    @pytest.fixture(autouse=True)
    def _each_loader(self, yaml_backend: str) -> None:
        """Whatever the runner writes must read back under either loader."""

    def test_task_round_trip(self, queue_dir: Path) -> None:
        t = Task(
            id="001-fiedler",
            title="Extract Fiedler 2019 fremanezumab",
            prompt="...",
            allowed_tools=["Read", "Write"],
            tags=["paper", "popPK"],
            effort="high",
        )
        path = task_path_for(queue_dir, t.id)
        write_task_atomic(t, path)
        loaded = load_task(path)
        assert loaded == t

    def test_state_round_trip(self, queue_dir: Path) -> None:
        when = datetime(2026, 5, 3, 18, 0, tzinfo=UTC)
        run = RunRecord(
            attempt=1,
            started_at=when,
            finished_at=when,
            stop_reason="end_turn",
            duration_s=1.5,
            usage=TokenUsage(input_tokens=10, output_tokens=20),
        )
        s = TaskState(
            task_id="001",
            status="completed",
            attempts=1,
            session_id="sess-abc",
            last_started_at=when,
            last_finished_at=when,
            stop_reason="end_turn",
            runs=[run],
        )
        path = state_path_for(queue_dir, s.task_id)
        write_state_atomic(s, path)
        loaded = load_state(path)
        assert loaded == s
        assert loaded.runs[0].usage.total_tokens == 30

    def test_state_round_trip_with_unknown_cost(self, queue_dir: Path) -> None:
        """A cost claude reported but the runner could not use is ``null``."""
        when = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
        run = RunRecord(
            attempt=1,
            started_at=when,
            finished_at=when,
            stop_reason="end_turn",
            duration_s=1.5,
            cost_usd=None,
        )
        s = TaskState(task_id="002", status="completed", attempts=1, runs=[run])
        path = state_path_for(queue_dir, s.task_id)
        write_state_atomic(s, path)
        assert "cost_usd: null" in path.read_text(encoding="utf-8")
        loaded = load_state(path)
        assert loaded == s
        assert loaded.runs[0].cost_usd is None


class TestAtomicity:
    def test_write_uses_replace_not_truncate(self, queue_dir: Path) -> None:
        """A reader that has the state file open when it is rewritten keeps reading the old
        file whole, and the path becomes a new file: the write is a rename, not a truncate."""
        path = state_path_for(queue_dir, "001")
        assert_a_rewrite_replaces_the_file(
            path,
            lambda: write_state_atomic(TaskState(task_id="001", status="pending"), path),
            lambda: write_state_atomic(
                TaskState(task_id="001", status="running", attempts=1), path
            ),
        )
        assert load_state(path).status == "running"

    def test_two_writes_load_as_each_state(self, queue_dir: Path) -> None:
        path = state_path_for(queue_dir, "001")
        write_state_atomic(TaskState(task_id="001", status="pending"), path)
        assert load_state(path).status == "pending"
        write_state_atomic(TaskState(task_id="001", status="running", attempts=1), path)
        assert load_state(path).status == "running"

    def test_no_tmp_files_left_behind(self, queue_dir: Path) -> None:
        path = state_path_for(queue_dir, "001")
        write_state_atomic(TaskState(task_id="001"), path)
        leftovers = list(path.parent.glob(".*tmp*"))
        assert leftovers == []


class TestHugeIntegerInState:
    @pytest.fixture(autouse=True)
    def _each_loader(self, yaml_backend: str) -> None:
        """Both loaders must turn it into a QueueSchemaError."""

    def test_a_pid_past_the_digit_limit_is_a_schema_error(self, queue_dir: Path) -> None:
        """PyYAML's ``construct_yaml_int`` raises a bare ValueError for an
        integer past the interpreter's digit limit. Callers catch only
        QueueIOError and QueueSchemaError, so it must arrive as a
        QueueSchemaError."""
        path = state_path_for(queue_dir, "001")
        path.write_text(f"schema_version: 2\ntask_id: '001'\npid: {PAST_DIGIT_LIMIT}\n")
        expected = f"{path}: invalid YAML: {digit_limit_error()}"
        with pytest.raises(QueueSchemaError, match=f"^{re.escape(expected)}$"):
            load_state(path)


class TestSchemaVersionGuard:
    @pytest.fixture(autouse=True)
    def _each_loader(self, yaml_backend: str) -> None:
        """The guard must hold under either loader."""

    def test_unversioned_yaml_uses_default(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text("id: x\ntitle: T\nprompt: P\n")
        loaded = load_task(path)
        assert loaded.schema_version == CURRENT_SCHEMA_VERSION

    def test_wrong_schema_version_rejected(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text("schema_version: 99\nid: x\ntitle: T\nprompt: P\n")
        with pytest.raises(QueueSchemaError, match="schema_version=99"):
            load_task(path)


class TestErrorHandling:
    @pytest.fixture(autouse=True)
    def _each_loader(self, yaml_backend: str) -> None:
        """Every loader error must still surface as a QueueSchemaError."""

    def test_invalid_yaml_raises(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text(":\n: : :\n")
        with pytest.raises(QueueSchemaError, match="invalid YAML"):
            load_task(path)

    def test_non_mapping_yaml_rejected(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text("- just\n- a\n- list\n")
        with pytest.raises(QueueSchemaError, match="mapping"):
            load_task(path)

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (b"", "top-level YAML must be a mapping"),
            (b"# only a comment\n", "top-level YAML must be a mapping"),
            (b"just a scalar\n", "top-level YAML must be a mapping"),
            (b"id: a\n---\nid: b\n", "invalid YAML: expected a single document"),
            (b"id: caf\xe9\n", "invalid YAML"),
            (b"id: x\x00y\n", "invalid YAML"),
            (
                f"id: x\nmax_tokens_override: {PAST_DIGIT_LIMIT}\n".encode(),
                f"invalid YAML: {re.escape(digit_limit_error())}$",
            ),
        ],
        ids=[
            "empty",
            "comment-only",
            "scalar",
            "two-documents",
            "not-utf8",
            "nul-byte",
            "int-past-digit-limit",
        ],
    )
    def test_degenerate_input_is_a_schema_error(
        self, queue_dir: Path, content: bytes, message: str
    ) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_bytes(content)
        with pytest.raises(QueueSchemaError, match=message):
            load_task(path)

    def test_missing_file_is_an_io_error(self, queue_dir: Path) -> None:
        with pytest.raises(QueueIOError, match="failed to read"):
            load_task(task_path_for(queue_dir, "absent"))

    def test_read_failure_is_an_io_error_not_a_schema_error(
        self, queue_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``reconcile_corrupt`` quarantines a state file on a schema error
        but skips an I/O error as transient, so an EIO raised while the
        loader reads (LibYAML reads through a C callback) must still
        surface as a QueueIOError."""
        path = task_path_for(queue_dir, "x")
        path.write_text("id: x\ntitle: T\nprompt: P\n")

        class FailingRead(io.RawIOBase):
            def readable(self) -> bool:
                return True

            def readinto(self, buffer: Any) -> int:
                raise OSError(errno.EIO, "Input/output error")

        real_open = Path.open

        def open_failing(self: Path, *args: Any, **kwargs: Any) -> Any:
            return FailingRead() if self == path else real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_failing)
        with pytest.raises(QueueIOError, match="Input/output error"):
            load_task(path)

    def test_validation_failure_surfaces(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text("id: x\ntitle: T\nprompt: P\npriority: urgent\n")
        with pytest.raises(QueueSchemaError):
            load_task(path)

    def test_write_to_missing_dir_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "nope" / "x.yaml"
        with pytest.raises(QueueIOError, match="parent dir"):
            write_state_atomic(TaskState(task_id="x"), path)

    def test_oversized_yaml_rejected_before_parse(self, queue_dir: Path) -> None:
        """A pathological YAML larger than the size limit is rejected on
        stat, before the YAML parser can expand it and stall a tick."""
        path = task_path_for(queue_dir, "x")
        # Valid YAML mapping, but padded with a comment past the limit so
        # the rejection is purely size-driven (not a parse/validation fail).
        padding = "#" + ("y" * (MAX_YAML_BYTES + 1))
        path.write_text(f"id: x\ntitle: T\nprompt: P\n{padding}\n")
        assert path.stat().st_size > MAX_YAML_BYTES
        with pytest.raises(QueueSchemaError, match="exceeds limit"):
            load_task(path)

    def test_at_limit_yaml_loads(self, queue_dir: Path) -> None:
        """A file at exactly the limit is accepted — the guard rejects
        only strictly-larger files."""
        path = task_path_for(queue_dir, "x")
        body = "id: x\ntitle: T\nprompt: P\n"
        # body + "#" (1) + pad_len "y"s + "\n" (1) == MAX_YAML_BYTES
        pad_len = MAX_YAML_BYTES - len(body.encode()) - 2
        path.write_text(f"{body}#{'y' * pad_len}\n")
        assert path.stat().st_size == MAX_YAML_BYTES
        loaded = load_task(path)
        assert loaded.id == "x"


class TestListing:
    @pytest.mark.parametrize("lister", [list_pending_tasks, iter_pending_tasks])
    def test_list_pending_returns_sorted(
        self, queue_dir: Path, lister: Callable[[Path], Iterator[Path]]
    ) -> None:
        td = todo_dir(queue_dir)
        for tid in ("003-c", "001-a", "002-b"):
            (td / f"{tid}.yaml").write_text(f"id: {tid}\ntitle: T\nprompt: P\n")
        (td / "notes.txt").write_text("not a task\n")
        names = [p.stem for p in lister(queue_dir)]
        assert names == ["001-a", "002-b", "003-c"]

    @pytest.mark.parametrize("lister", [list_state_files, iter_state_files])
    def test_list_states_returns_sorted_state_yaml_only(
        self, queue_dir: Path, lister: Callable[[Path], Iterator[Path]]
    ) -> None:
        for tid in ("003-c", "001-a", "002-b"):
            write_state_atomic(TaskState(task_id=tid), state_path_for(queue_dir, tid))
        directory = state_path_for(queue_dir, "001-a").parent
        (directory / "notes.txt").write_text("not a state file\n")
        (directory / ".004-d.yaml.abc123.tmp").write_text("half written\n")
        assert [p.name for p in lister(queue_dir)] == ["001-a.yaml", "002-b.yaml", "003-c.yaml"]


class TestLoaderSelection:
    @requires_libyaml
    def test_parses_with_libyaml_when_available(
        self, queue_dir: Path, loaders_used: list[type]
    ) -> None:
        """The speedup depends on this. A change that quietly fell back to
        the pure-Python loader would pass every other test."""
        path = task_path_for(queue_dir, "x")
        path.write_text("id: x\ntitle: T\nprompt: P\n")
        load_task(path)
        assert len(loaders_used) == 1
        assert issubclass(loaders_used[0], yaml.CSafeLoader)

    def test_falls_back_to_safe_loader_without_libyaml(
        self, monkeypatch: pytest.MonkeyPatch, queue_dir: Path, loaders_used: list[type]
    ) -> None:
        c_loader = getattr(yaml, "CSafeLoader", None)
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
        path = task_path_for(queue_dir, "x")
        path.write_text("id: x\ntitle: T\nprompt: P\n")
        assert load_task(path) == Task(id="x", title="T", prompt="P")
        assert len(loaders_used) == 1
        assert issubclass(loaders_used[0], yaml.SafeLoader)
        assert c_loader is None or not issubclass(loaders_used[0], c_loader)
        # Errors still translate on the fallback path.
        path.write_text(":\n: : :\n")
        with pytest.raises(QueueSchemaError, match="invalid YAML"):
            load_task(path)

    def test_imports_and_loads_without_libyaml(self) -> None:
        """Deleting ``yaml.CSafeLoader`` after import (the fallback test
        above) cannot catch a module that fails to IMPORT on such a build,
        so a fresh interpreter imports PyYAML the way a LibYAML-less build
        has it and must read the fullest fixture exactly as this one does."""
        path = QUEUE_FIXTURES / "tasks" / "runner_written.yaml"
        assert _load_task_in_child(path, "pure-python") == load_task(path).model_dump_json() + "\n"

    def test_loader_class_is_built_once_per_base(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``_yaml_loader()`` runs once per file, so the depth-limited class
        must be built once and reused, not rebuilt per call."""
        preferred = _yaml_loader()
        assert _yaml_loader() is preferred
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
        fallback = _yaml_loader()
        assert _yaml_loader() is fallback
        assert issubclass(fallback, yaml.SafeLoader)


class TestLoaderParity:
    """LibYAML's ``CSafeLoader`` and the pure-Python ``SafeLoader`` must
    build the same Task / TaskState from a queue file, or switching loaders
    would change what the runner dispatches."""

    def test_fixture_registry_matches_disk(self) -> None:
        """A fixture added on disk but not to FIXTURE_LOADERS would go
        untested, and an empty glob would make the parity test vacuous."""
        on_disk = sorted(
            p.relative_to(QUEUE_FIXTURES).as_posix() for p in QUEUE_FIXTURES.glob("*/*.yaml")
        )
        assert on_disk == sorted(FIXTURE_LOADERS)

    @requires_libyaml
    @pytest.mark.parametrize("variant", sorted(BYTE_VARIANTS))
    @pytest.mark.parametrize("name", sorted(FIXTURE_LOADERS))
    def test_both_loaders_build_identical_objects(
        self, name: str, variant: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        load = FIXTURE_LOADERS[name]
        path = tmp_path / Path(name).name
        path.write_bytes(BYTE_VARIANTS[variant]((QUEUE_FIXTURES / name).read_bytes()))

        c_loader = yaml.CSafeLoader
        assert issubclass(_yaml_loader(), c_loader)
        c_raw, c_obj = _load_yaml(path), load(path)
        monkeypatch.delattr(yaml, "CSafeLoader")
        assert not issubclass(_yaml_loader(), c_loader)
        py_raw, py_obj = _load_yaml(path), load(path)

        # repr() is strict about types and key order where == is not
        # (1 == 1.0 == True), so a scalar resolved differently cannot hide.
        assert repr(c_raw) == repr(py_raw)
        assert c_obj == py_obj
        # JSON keeps each datetime's UTC offset, which == on aware
        # datetimes ignores.
        assert c_obj.model_dump_json() == py_obj.model_dump_json()


class TestQueueFixtures:
    """Known answers for the parity fixtures. A fixture that quietly stopped
    exercising what it claims to would let the parity test pass vacuously."""

    @pytest.fixture(autouse=True)
    def _each_loader(self, yaml_backend: str) -> None:
        """Each loader must produce these answers on its own."""

    def test_runner_written_fixtures_populate_every_field(self) -> None:
        """Enumerates the schema: a new field fails here until the
        runner-written fixtures carry it, so the parity test covers it."""
        task = _load_yaml(QUEUE_FIXTURES / "tasks" / "runner_written.yaml")
        assert set(task) == set(Task.model_fields)
        assert [set(r) for r in task["requires"]] == [set(ReadinessRequirement.model_fields)] * 2
        state = _load_yaml(QUEUE_FIXTURES / "states" / "runner_written.yaml")
        assert set(state) == set(TaskState.model_fields)
        assert set(state["hold"]) == set(TaskHold.model_fields)
        assert [set(f) for f in state["hold"]["inputs"]] == [set(InputFingerprint.model_fields)] * 2
        assert [set(run) for run in state["runs"]] == [set(RunRecord.model_fields)] * 2
        assert [set(r) for r in state["provider_refusals"]] == [set(ProviderRefusal.model_fields)]
        assert [set(run["usage"]) for run in state["runs"]] == [set(TokenUsage.model_fields)] * 2

    def test_runner_written_task_decodes_escapes(self) -> None:
        """``safe_dump`` escapes non-ASCII text, so this fixture drives the
        scanners' ``\\x`` / ``\\u`` / ``\\U`` escape decoding."""
        path = QUEUE_FIXTURES / "tasks" / "runner_written.yaml"
        text = path.read_text(encoding="utf-8")
        for escape in ("\\xE9", "\\u4E2D", "\\U0001F600", "\\t"):
            assert escape in text
        assert "Ménière, 中文, 😀, and a tab\there." in load_task(path).prompt

    def test_hand_authored_task_resolves_yaml_1_1_scalars(self) -> None:
        raw = _load_yaml(QUEUE_FIXTURES / "tasks" / "hand_authored.yaml")
        assert raw["title"] == "It's hand-written: with a colon"
        assert raw["weekly_critical"] is True
        assert raw["weekly_deferrable"] is False
        assert raw["account"] is None
        assert raw["tags"] == ["hand-written", "on"]
        assert type(raw["max_tokens_override"]) is int
        assert raw["max_tokens_override"] == 1_500_000
        assert raw["max_duration_s_override"] == 3600.5
        assert raw["additional_dirs"] == [raw["working_dir"]]
        assert raw["requires"] == [
            {"kind": "file", "path": "inputs/paper.pdf", "note": "lead PDF, folded onto one line"},
            {
                "kind": "file",
                "path": "inputs/supplement.pdf",
                "note": "supplement (merge key; path and note overridden)",
            },
            {"kind": "sidecar_response"},
        ]
        assert raw["prompt"].startswith("# Goal\n\nExtract the model from `inputs/paper.pdf`.\n")
        assert "\n  - a more-indented line, kept verbatim" in raw["prompt"]
        assert raw["prompt"].endswith("Non-ASCII stays raw: Ménière, 中文, 😀.\n")

    def test_hand_edited_state_resolves_unquoted_timestamps(self) -> None:
        raw = _load_yaml(QUEUE_FIXTURES / "states" / "hand_edited.yaml")
        assert raw["last_started_at"] == datetime(2026, 9, 24, 21, 5, 1, 500_000, tzinfo=UTC)
        assert raw["last_finished_at"] == datetime(2026, 9, 24, 21, 7, 22, 828_054, tzinfo=UTC)
        assert raw["last_heartbeat_at"] == datetime(2026, 9, 24, 21, 7, 22, tzinfo=UTC)
        ist = timezone(timedelta(hours=5, minutes=30))
        assert raw["next_eligible_at"] == datetime(2026, 9, 25, 9, 0, tzinfo=ist)
        assert raw["next_eligible_at"].utcoffset() == timedelta(hours=5, minutes=30)
        assert (
            raw["deferred_reason"] == "pre-dispatch hook deferred: supplement still downloading\n"
        )
        assert raw["error"] == "first line\nsecond line\n\n"
        run = raw["runs"][0]
        assert run["usage"] == {"input_tokens": 1000, "output_tokens": 20, "cache_read_tokens": 0}
        assert (run["cost_usd"], run["duration_s"]) == (0.5, 141.28)


class TestDepthLimit:
    @pytest.fixture(autouse=True)
    def _each_loader(self, yaml_backend: str) -> None:
        """The limit must hold under either loader."""

    def test_nesting_at_the_limit_parses(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text(_task_nested(MAX_YAML_DEPTH))
        node: Any = _load_yaml(path)
        levels = 1
        while not isinstance(node, str):
            node = node["tags"] if isinstance(node, dict) else node[0]
            levels += 1
        assert (node, levels) == ("x", MAX_YAML_DEPTH)

    def test_nesting_past_the_limit_is_a_schema_error(self, queue_dir: Path) -> None:
        path = task_path_for(queue_dir, "x")
        path.write_text(_task_nested(MAX_YAML_DEPTH + 1))
        with pytest.raises(QueueSchemaError) as excinfo:
            load_task(path)
        lines = str(excinfo.value).splitlines()
        assert lines[0] == f"{path}: invalid YAML: while composing a collection"
        # The error points at the level-64 list holding the too-deep node:
        # the 63rd "[" after "tags: ", i.e. 0-based column 6 + 62.
        assert lines[1].startswith(f'  in "{path}", line 4, column 69')
        assert lines[-1] == (
            f"found a node nested more than {MAX_YAML_DEPTH} levels deep (MAX_YAML_DEPTH)"
        )

    def test_wide_documents_are_not_deep(self, queue_dir: Path) -> None:
        """Depth counts nesting, not nodes: many siblings stay shallow."""
        tags = [f"t{i}" for i in range(10 * MAX_YAML_DEPTH)]
        path = task_path_for(queue_dir, "x")
        write_task_atomic(Task(id="x", title="T", prompt="P", tags=tags), path)
        assert load_task(path).tags == tags

    def test_deep_block_nesting_stops_at_the_limit(self, queue_dir: Path) -> None:
        """LibYAML 0.2.6's own 1,000-level limit comes first only on flow
        nesting, which its scanner reads ahead; block nesting that deep
        still stops at MAX_YAML_DEPTH under either loader."""
        path = task_path_for(queue_dir, "x")
        path.write_text(
            "id: x\ntitle: T\nprompt: P\ntags:\n" + "- " * (LIBYAML_MAX_NESTING + 1) + "x\n"
        )
        with pytest.raises(QueueSchemaError) as excinfo:
            load_task(path)
        # The error points at the level-64 list: the root mapping is level 1
        # and the first "- " level 2, so it is the 63rd "- ", 0-based column
        # 2 * 62, printed 1-based.
        assert str(excinfo.value) == (
            f"{path}: invalid YAML: while composing a collection\n"
            f'  in "{path}", line 5, column {2 * (MAX_YAML_DEPTH - 2) + 1}\n'
            f"found a node nested more than {MAX_YAML_DEPTH} levels deep (MAX_YAML_DEPTH)"
        )

    def test_pathological_nesting_is_a_schema_error_not_a_crash(
        self, yaml_backend: str, tmp_path: Path
    ) -> None:
        """Unbounded, 100,000 levels (a 100 KB file, well under
        MAX_YAML_BYTES) overflow the C stack and SEGFAULT ``CSafeLoader`` on
        LibYAML 0.2.5, killing the supervisor on every tick, and make
        ``SafeLoader`` raise ``RecursionError``, which escapes
        ``except QueueSchemaError``. LibYAML 0.2.6 stops at its own limit
        first (see ``_deep_nesting``)."""
        path = tmp_path / "deep.yaml"
        path.write_bytes(b"id: x\ntitle: T\nprompt: P\ntags: " + b"[" * 100_000 + b"\n")
        assert path.stat().st_size < MAX_YAML_BYTES
        assert (
            _load_task_in_child(path, yaml_backend) == deep_nesting_error(path, yaml_backend) + "\n"
        )


_LONE_SURROGATES = chr(0xD83D) + chr(0xDE00)
"""Two lone surrogates, built with chr(): CPython joins an escaped pair
written inside one string literal into a single character (U+1F600)."""

DIVERGENT_INPUTS: dict[str, tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = {
    "tab after a colon": ("title:\tT\n", {"title": "T"}, None),
    "trailing tab": ("title: T\t\n", {"title": "T"}, None),
    "tab inside a plain scalar": ("title: a\tb\n", {"title": "a\tb"}, None),
    "tab in a flow sequence": ("tags: [a,\tb]\n", {"tags": ["a", "b"]}, None),
    "escaped surrogate pair": ('title: "\\ud83d\\ude00"\n', None, {"title": _LONE_SURROGATES}),
    "%YAML 1.3 directive": ("%YAML 1.3\n---\ntitle: T\n", None, {"title": "T"}),
    "unknown directive": ("%FOO bar\n---\ntitle: T\n", None, {"title": "T"}),
}
"""case -> (YAML, what libyaml parses, what pure-python parses); ``None``
means that loader rejects the file as ``invalid YAML``. Pinned as parsed
mappings because that is where the loaders differ."""


class TestLoaderDivergence:
    """Inputs on which the two loaders disagree, pinned so that a PyYAML or
    LibYAML upgrade that changes one is noticed and ``_yaml_loader``'s
    docstring kept true. Only the scanners differ, and only on hand-written
    edge cases: ``write_task_atomic`` / ``write_state_atomic`` never emit
    any of them."""

    @pytest.mark.parametrize("case", sorted(DIVERGENT_INPUTS))
    def test_outcome(self, case: str, yaml_backend: str, queue_dir: Path) -> None:
        text, under_libyaml, under_pure_python = DIVERGENT_INPUTS[case]
        expected = under_libyaml if yaml_backend == "libyaml" else under_pure_python
        path = task_path_for(queue_dir, "x")
        path.write_text(text, encoding="utf-8")
        if expected is None:
            with pytest.raises(QueueSchemaError, match="invalid YAML"):
                _load_yaml(path)
        else:
            assert repr(_load_yaml(path)) == repr(expected)

    def test_pure_python_surrogates_are_not_the_character(
        self, monkeypatch: pytest.MonkeyPatch, queue_dir: Path
    ) -> None:
        """``SafeLoader`` accepting an escaped surrogate pair is no better
        than ``CSafeLoader`` rejecting it: the result is two lone surrogates,
        not the emoji, and text holding them cannot be encoded as UTF-8."""
        monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
        path = task_path_for(queue_dir, "x")
        path.write_text('title: "\\ud83d\\ude00"\n')
        title = _load_yaml(path)["title"]
        assert [hex(ord(ch)) for ch in title] == ["0xd83d", "0xde00"]
        with pytest.raises(UnicodeEncodeError):
            title.encode("utf-8")


def _missing(base: Path) -> Path:
    return base / "no-such-queue"


def _a_file(base: Path) -> Path:
    path = base / "queue.txt"
    path.write_text("", encoding="utf-8")
    return path


def _dangling_symlink(base: Path) -> Path:
    path = base / "link"
    path.symlink_to(base / "gone", target_is_directory=True)
    return path


NOT_A_QUEUE_DIR: dict[str, Callable[[Path], Path]] = {
    "missing": _missing,
    "a-file": _a_file,
    "dangling-symlink": _dangling_symlink,
}
"""Each way a ``--queue`` or a registered path can fail to be a directory."""


class TestRequireQueueDir:
    """The check that turns a ``--queue`` that is not a directory into a clear error."""

    def test_existing_directory_is_returned_resolved(self, tmp_path: Path) -> None:
        queue = tmp_path / "q"
        queue.mkdir()
        assert require_queue_dir(queue) == queue.resolve()

    def test_relative_path_is_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "q").mkdir()
        monkeypatch.chdir(tmp_path)
        assert require_queue_dir(Path("q")) == (tmp_path / "q").resolve()

    def test_symlink_to_a_directory_is_followed(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        assert require_queue_dir(link) == real.resolve()

    @pytest.mark.parametrize("make", NOT_A_QUEUE_DIR.values(), ids=NOT_A_QUEUE_DIR.keys())
    def test_not_a_directory_raises_and_creates_nothing(
        self, tmp_path: Path, make: Callable[[Path], Path]
    ) -> None:
        base = tmp_path / "base"
        base.mkdir()
        path = make(base)
        before = sorted(p.name for p in base.iterdir())
        with pytest.raises(NotADirectoryError) as excinfo:
            require_queue_dir(path)
        assert str(excinfo.value) == f"not an existing directory: {path.resolve()}"
        assert sorted(p.name for p in base.iterdir()) == before

    @pytest.mark.skipif(os.geteuid() == 0, reason="root is not denied by directory permissions")
    def test_unsearchable_parent_counts_as_missing(self, tmp_path: Path) -> None:
        """Path.is_dir would raise PermissionError here on Python 3.12 and 3.13."""
        locked = tmp_path / "locked"
        queue = locked / "q"
        queue.mkdir(parents=True)
        locked.chmod(0o000)
        try:
            with pytest.raises(NotADirectoryError) as excinfo:
                require_queue_dir(queue)
        finally:
            locked.chmod(0o700)
        assert str(excinfo.value) == f"not an existing directory: {queue.resolve()}"


_QUEUE_DIR_EXTRA_ARGS: dict[str, tuple[str, ...]] = {
    "state_file_path": ("t1",),
    "state_path_for": ("t1",),
    "task_path_for": ("t1",),
}
"""What the store functions that take more than ``queue_dir`` get after it."""


def _queue_dir_functions() -> dict[str, Callable[..., Any]]:
    """Every public ``queue.store`` function whose first parameter is ``queue_dir``."""
    return {
        name: fn
        for name, fn in inspect.getmembers(store_mod, inspect.isfunction)
        if fn.__module__ == store_mod.__name__
        and not name.startswith("_")
        and next(iter(inspect.signature(fn).parameters), None) == "queue_dir"
    }


class TestNeverCreatesTheQueue:
    """No store function creates a queue directory that is not there.

    :func:`queue_runtime_dir` and :func:`todo_dir` used to pass
    ``parents=True``, so every reader recreated a mistyped, deleted or
    moved queue and then reported it empty. The functions are enumerated,
    so one added later is covered.
    """

    def test_finds_the_queue_dir_functions(self) -> None:
        # Equality, so that a new function is looked at: it may need
        # arguments in _QUEUE_DIR_EXTRA_ARGS.
        assert set(_queue_dir_functions()) == {
            "iter_pending_tasks",
            "iter_state_files",
            "list_pending_tasks",
            "list_state_files",
            "queue_runtime_dir",
            "remove_orphan_state_locks",
            "require_queue_dir",
            "runtime_path",
            "state_dir",
            "state_file_path",
            "state_path_for",
            "task_path_for",
            "todo_dir",
        }

    @pytest.mark.parametrize("name", sorted(_queue_dir_functions()))
    @pytest.mark.parametrize("make", NOT_A_QUEUE_DIR.values(), ids=NOT_A_QUEUE_DIR.keys())
    def test_raises_and_creates_nothing(
        self, tmp_path: Path, make: Callable[[Path], Path], name: str
    ) -> None:
        base = tmp_path / "base"
        base.mkdir()
        path = make(base)
        before = sorted(p.name for p in base.iterdir())
        fn = _queue_dir_functions()[name]
        # mkdir under a file fails with ENOTDIR, under a missing directory
        # or a dangling symlink with ENOENT; require_queue_dir says so itself.
        expected = (
            NotADirectoryError
            if name == "require_queue_dir" or path.is_file()
            else FileNotFoundError
        )
        with pytest.raises(expected):
            result = fn(path, *_QUEUE_DIR_EXTRA_ARGS.get(name, ()))
            if inspect.isgenerator(result):
                list(result)
        assert sorted(p.name for p in base.iterdir()) == before

    def test_the_readers_create_nothing_in_a_queue(self, tmp_path: Path) -> None:
        """A queue with no runtime directory or ``todo/`` yet has no state
        files and no tasks, and reading it that way leaves it so."""
        queue = tmp_path / "q"
        queue.mkdir()
        assert runtime_path(queue) == queue / ".claude_task_runner"
        assert state_file_path(queue, "t1") == queue / ".claude_task_runner" / "state" / "t1.yaml"
        assert list(iter_state_files(queue)) == []
        assert list(iter_pending_tasks(queue)) == []
        assert list(queue.iterdir()) == []

    def test_existing_queue_gets_its_subdirectories(self, queue_dir: Path) -> None:
        todo_dir(queue_dir)
        queue_runtime_dir(queue_dir)
        assert sorted(p.relative_to(queue_dir).as_posix() for p in queue_dir.rglob("*")) == [
            ".claude_task_runner",
            ".claude_task_runner/logs",
            ".claude_task_runner/sidecar",
            ".claude_task_runner/state",
            "todo",
        ]


class TestRetiredTaskKeys:
    """``force_dispatch_in_eow`` left :class:`Task`; files that set it still load."""

    def _write(self, tmp_path: Path, extra: str = "") -> Path:
        path = tmp_path / "t1.yaml"
        path.write_text(f"id: t1\ntitle: T\nprompt: p\n{extra}", encoding="utf-8")
        return path

    def test_retired_key_loads_with_one_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = self._write(tmp_path, "force_dispatch_in_eow: true\n")
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.queue.store"):
            first = load_task(path)
            second = load_task(path)  # the orchestrator reloads every tick
        assert first == second
        assert first.id == "t1"
        assert "force_dispatch_in_eow" not in first.model_dump()
        assert [r.getMessage() for r in caplog.records] == [
            f"{path}: ignoring the retired key 'force_dispatch_in_eow' (it overrode the "
            "end-of-week push's runtime guard, and ADR-0022 removed that push); "
            "delete it from the file"
        ]

    def test_file_without_retired_key_logs_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.queue.store"):
            load_task(self._write(tmp_path))
        assert caplog.records == []

    def test_the_model_itself_rejects_the_key(self) -> None:
        """Only the loader forgives the key; no code can set it on a Task."""
        with pytest.raises(ValidationError, match="force_dispatch_in_eow"):
            Task.model_validate(
                {"id": "t1", "title": "T", "prompt": "p", "force_dispatch_in_eow": True}
            )

    def test_other_unknown_keys_still_fail(self, tmp_path: Path) -> None:
        path = self._write(tmp_path, "force_dispatch_in_eow_typo: true\n")
        with pytest.raises(QueueSchemaError, match="force_dispatch_in_eow_typo"):
            load_task(path)


class TestRetiredEffortSpellings:
    """``extra_high`` became ``xhigh``, the claude CLI's name for it (ADR-0010).

    The CLI ignores an ``--effort`` it does not know and runs at its default,
    so a task YAML written before the rename is read with the new name."""

    def _write(self, tmp_path: Path, effort: str) -> Path:
        path = tmp_path / "t1.yaml"
        path.write_text(f"id: t1\ntitle: T\nprompt: p\neffort: {effort}\n", encoding="utf-8")
        return path

    def test_old_spelling_loads_as_the_new_one_with_one_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = self._write(tmp_path, "extra_high")
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.queue.store"):
            first = load_task(path)
            second = load_task(path)  # the orchestrator reloads every tick
        assert first.effort == second.effort == "xhigh"
        assert [r.getMessage() for r in caplog.records] == [
            f"{path}: reading effort 'extra_high' as 'xhigh', the claude CLI's name; "
            "update the file"
        ]
        # The file is read, never rewritten.
        assert "effort: extra_high\n" in path.read_text(encoding="utf-8")

    def test_each_file_is_warned_about(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
        paths = [self._write(tmp_path / name, "extra_high") for name in ("a", "b")]
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.queue.store"):
            for p in paths:
                load_task(p)
        assert [r.getMessage().split(":")[0] for r in caplog.records] == [str(p) for p in paths]

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max", "EXTRA_HIGH"])
    def test_other_efforts_load_unchanged_and_silently(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, effort: str
    ) -> None:
        """Only the exact old spelling is renamed. The effort gate is
        case-sensitive, so ``EXTRA_HIGH`` stays as written and is parked."""
        with caplog.at_level(logging.WARNING, logger="claude_task_runner.queue.store"):
            task = load_task(self._write(tmp_path, effort))
        assert task.effort == effort
        assert caplog.records == []

    def test_the_model_itself_keeps_the_spelling(self) -> None:
        """Only the loader renames; a Task built in code keeps what it is given,
        and the effort gate refuses it with a pointer to the new name."""
        task = Task.model_validate(
            {"id": "t1", "title": "T", "prompt": "p", "effort": "extra_high"}
        )
        assert task.effort == "extra_high"


def test_state_drops_the_retired_spawn_identity_keys(tmp_path: Path) -> None:
    """A state written with the spawn identity inline (it now lives beside
    the stream log) still loads, without those keys, and is written back
    without them."""
    path = tmp_path / "t.yaml"
    path.write_text(
        "schema_version: 2\ntask_id: t\nstatus: running\npid: 4242\n"
        "worker_boot_id: 5b0d3a5e-2f1c-4c55-9a3e-8d6f2b7c1e44\nworker_start_ticks: 91641447\n"
    )
    state = load_state(path)
    assert (state.task_id, state.status, state.pid) == ("t", "running", 4242)
    write_state_atomic(state, path)
    text = path.read_text()
    assert "worker_boot_id" not in text
    assert "worker_start_ticks" not in text


def test_write_json_atomic_writes_and_leaves_no_temp_file_when_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "lease.json"
    store_mod.write_json_atomic(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}

    def full(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(store_mod.os, "fsync", full)
    with pytest.raises(OSError, match="No space left"):
        store_mod.write_json_atomic(target, {"a": 2})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["lease.json"]
    assert json.loads(target.read_text()) == {"a": 1}


# ---------------------------------------------------------------------------
# recheck_state: the shared recheck of a write decided from an earlier read
# ---------------------------------------------------------------------------


def test_recheck_finds_the_state_read_before(tmp_path: Path) -> None:
    path = tmp_path / "t.yaml"
    seen = TaskState(task_id="t", status="failed", attempts=1)
    write_state_atomic(seen, path)
    assert store_mod.recheck_state(path, seen) == store_mod.StateRecheck(True, seen)


def test_recheck_returns_the_state_that_replaced_it(tmp_path: Path) -> None:
    path = tmp_path / "t.yaml"
    now = TaskState(task_id="t", status="deferred")
    write_state_atomic(now, path)
    seen = TaskState(task_id="t", status="failed")
    assert store_mod.recheck_state(path, seen) == store_mod.StateRecheck(False, now)


@pytest.mark.parametrize(
    ("seen", "missing_as_empty", "expected"),
    [
        (None, False, store_mod.StateRecheck(True, None)),
        (TaskState(task_id="t"), False, store_mod.StateRecheck(False, None)),
        (TaskState(task_id="t"), True, store_mod.StateRecheck(True, TaskState(task_id="t"))),
        (
            TaskState(task_id="t", status="failed"),
            True,
            store_mod.StateRecheck(False, TaskState(task_id="t")),
        ),
        (None, True, store_mod.StateRecheck(True, None)),
    ],
    ids=["none-seen", "state-seen", "empty-seen-as-empty", "state-seen-as-empty", "none-as-empty"],
)
def test_recheck_of_a_missing_file(
    tmp_path: Path,
    seen: TaskState | None,
    missing_as_empty: bool,
    expected: store_mod.StateRecheck,
) -> None:
    got = store_mod.recheck_state(tmp_path / "t.yaml", seen, missing_as_empty=missing_as_empty)
    assert got == expected


def test_recheck_of_a_file_that_does_not_parse_returns_its_error(tmp_path: Path) -> None:
    path = tmp_path / "t.yaml"
    path.write_text("status: [unterminated\n", encoding="utf-8")
    got = store_mod.recheck_state(path, TaskState(task_id="t"), missing_as_empty=True)
    assert (got.same, got.current) == (False, None)
    assert isinstance(got.error, QueueSchemaError)


def test_recheck_of_a_file_that_cannot_be_read_returns_its_error(tmp_path: Path) -> None:
    """A directory in the state file's place: read fails with an OSError that is not
    a missing file, so it is not taken for one."""
    path = tmp_path / "t.yaml"
    path.mkdir()
    got = store_mod.recheck_state(path, None)
    assert (got.same, got.current) == (False, None)
    assert isinstance(got.error, QueueIOError)
    assert not isinstance(got.error.__cause__, FileNotFoundError)
