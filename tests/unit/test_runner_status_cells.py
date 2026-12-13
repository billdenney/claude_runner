"""The runner-status report: what it reads from a state file, and how it writes table cells.

report.py is a standalone script (it runs under the system python3), so it is imported from its file.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

REPORT = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "claude_task_runner"
    / "skills"
    / "runner-status"
    / "report.py"
)


@pytest.fixture(scope="module")
def report() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runner_status_report_cells", REPORT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestTheStatusAStateFileNames:
    """A person may edit a state file; the runner's own YAML loader reads these forms too."""

    @pytest.mark.parametrize(
        ("line", "status"),
        [
            ("status: pending", "pending"),
            ('status: "pending"', "pending"),
            ("status: 'pending'", "pending"),
            ("status: pending # parked by hand", "pending"),
            ("status:   awaiting_sidecar   ", "awaiting_sidecar"),
            ('status: "failed_circuit_breaker" # note', "failed_circuit_breaker"),
            ("status: pending\t# tab before the comment", "pending"),
            ("status: pending #no space after the hash", "pending"),
            ("status: a#b", "a#b"),
            ("status: a#b # a comment", "a#b"),
            ('status: "a # b"', "a # b"),
        ],
    )
    def test_the_forms_yaml_reads_the_same(
        self, report: ModuleType, tmp_path: Path, line: str, status: str
    ) -> None:
        path = tmp_path / "t.yaml"
        path.write_text(f"task_id: t\nattempts: 1\n{line}\nlast_started_at: null\n")
        assert report._status_of(str(path)) == status

    def test_a_file_that_is_not_utf8_is_still_read(
        self, report: ModuleType, tmp_path: Path
    ) -> None:
        """The reader must not depend on the locale: a stray byte elsewhere in the file is not
        a reason to count its state as unreadable."""
        path = tmp_path / "t.yaml"
        path.write_bytes(b"task_id: t\nnote: caf\xe9 \xff\nstatus: completed\n")
        assert report._status_of(str(path)) == "completed"

    @pytest.mark.parametrize(
        "text", ["task_id: t\n", "status:\n", "status: # nothing\n", "status: two words\n", ""]
    )
    def test_a_file_that_names_no_status_gives_none(
        self, report: ModuleType, tmp_path: Path, text: str
    ) -> None:
        path = tmp_path / "t.yaml"
        path.write_text(text)
        assert report._status_of(str(path)) is None

    def test_a_missing_file_gives_none(self, report: ModuleType, tmp_path: Path) -> None:
        assert report._status_of(str(tmp_path / "absent.yaml")) is None


class TestACellOfATable:
    @pytest.mark.parametrize(
        ("value", "cell"),
        [
            ("plain", "plain"),
            ("a|b", "a\\|b"),
            ("line one\nline two", "line one line two"),
            ("windows\r\nbreak", "windows break"),
            ("a | b\n  c", "a \\| b c"),
            ("ends with a break\n", "ends with a break"),
            (7, "7"),
        ],
    )
    def test_pipes_are_escaped_and_line_breaks_are_spaces(
        self, report: ModuleType, value: object, cell: str
    ) -> None:
        assert report._cell(value) == cell

    @pytest.mark.parametrize("value", [None, "", "\n", "  \r\n "])
    def test_nothing_is_the_marker_asked_for(self, report: ModuleType, value: object) -> None:
        assert report._cell(value) == "—"
        assert report._cell(value, empty="-") == "-"
        assert report._cell(value, empty="") == ""

    def test_a_missing_key_keeps_its_own_marker_and_a_null_is_a_dash(
        self, report: ModuleType
    ) -> None:
        record = {"a": None, "b": "", "c": "x"}
        assert report._nullable(record, "absent", "?") == "?"
        assert report._nullable(record, "a", "?") == "—"
        assert report._nullable(record, "b", "?") == "—"
        assert report._nullable(record, "c", "?") == "x"


class TestHowLongAnAffinityLasts:
    @pytest.mark.parametrize(
        ("seconds", "words"),
        [
            (5400, "90 minutes"),
            (3600, "60 minutes"),
            (120, "2 minutes"),
            (60, "1 minute"),
            (100, "100 seconds"),
            (20, "20 seconds"),
            (1, "1 second"),
            (29.6, "30 seconds"),
            (0, "0 seconds"),
            (0.4, "0 seconds"),
            (0.6, "1 second"),
            (59, "59 seconds"),
            (60.4, "60 seconds"),
        ],
    )
    def test_whole_minutes_stay_minutes_and_the_rest_is_seconds(
        self, report: ModuleType, seconds: float, words: str
    ) -> None:
        assert report._ttl_words(seconds) == words


def _facts(
    report: ModuleType, tmp_path: Path, snapshot: dict | None, accounts: dict | None
) -> object:
    return SimpleNamespace(
        runtime=tmp_path,
        snapshot=snapshot,
        snapshot_error=None,
        saved_at=None,
        accounts=report.CommandResult(accounts, None if accounts is not None else "none"),
    )


TRICKY = "a | b\nsecond line | c"
FLAT = "a \\| b second line \\| c"


def _pipes_in(row: str) -> int:
    """The unescaped ``|`` of a table row: its cell separators."""
    return len(re.findall(r"(?<!\\)\|", row))


def _tricky_snapshot() -> dict:
    return {
        "state": TRICKY,
        "schema_version": 3,
        "last_5h_util_pct": 12,
        "last_weekly_util_pct": 30,
        "in_flight": [{"account": "a", "task_id": TRICKY}],
        "since": TRICKY,
        "scheduled_wakeup_at": TRICKY,
        "last_5h_reset_at": TRICKY,
        "last_weekly_reset_at": TRICKY,
        "last_drift_message": TRICKY,
        "accounts": {
            TRICKY: {
                "state": TRICKY,
                "last_5h_util_pct": 12,
                "last_weekly_util_pct": 30,
                "target_concurrency": 1,
                "last_5h_reset_at": TRICKY,
                "last_weekly_reset_at": TRICKY,
                "scheduled_wakeup_at": TRICKY,
                "last_capture_at": TRICKY,
                "last_drift_message": TRICKY,
            }
        },
    }


def _tricky_accounts() -> dict:
    return {
        "accounts": [
            {
                "name": TRICKY,
                "max_concurrency": 2,
                "dispatch_cap": 1,
                "in_flight_count": 0,
                "paused": True,
                "policy_file": TRICKY,
                "policy_error": TRICKY,
                "weekly_catch_up_at": None,
            }
        ]
    }


def _tricky_holds() -> dict:
    return {
        "eligible": {"count": 3, "by_status": {TRICKY: 3}},
        "held": {TRICKY: 2},
        "completed": 4,
        "todo_tasks": 5,
        "parked_workers": [
            {
                "task_id": TRICKY,
                "pid": 4242,
                "started_at": TRICKY,
                "running": True,
                "past_cap": True,
            }
        ],
        "input_holds": [
            {"task_id": TRICKY, "since": TRICKY, "inputs": [{"path": TRICKY}, {"path": TRICKY}]}
        ],
        "review_holds": [{"task_id": TRICKY, "since": TRICKY, "reason": TRICKY}],
        "missing_dependencies": [{"task_id": TRICKY, "missing": [TRICKY, TRICKY]}],
        "unmeetable_dependencies": [{"task_id": TRICKY, "unmeetable": [{"id": TRICKY}]}],
    }


def _tables_of(text: str) -> list[tuple[str, list[str]]]:
    """Every markdown table in ``text``: its header line and its row lines. A table is a run of
    lines that start with ``|``; the second is the divider."""
    tables: list[tuple[str, list[str]]] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        if not lines[index].startswith("|"):
            index += 1
            continue
        start = index
        while index < len(lines) and lines[index].startswith("|"):
            index += 1
        run = lines[start:index]
        assert len(run) >= 2 and re.fullmatch(r"\|[-:| ]+\|", run[1]), run
        # A row closes with its own pipe on the same line, and a table ends at a blank line: a
        # cell with a line break in it leaves the rest of the row on a line of its own, and the
        # cell's own pipe can stand in for the row's closing one in a count of pipes.
        for line in run:
            assert line.endswith("|") and not line.endswith("\\|"), line
        assert index == len(lines) or lines[index] == "", (run[-1], lines[index])
        tables.append((run[0], run[2:]))
    return tables


class TestEveryTableKeepsItsShapeWhateverItsFieldsHold:
    """Runs the whole report on a queue directory in which every string it reads from a file
    holds ``TRICKY``, and parses every table in what it prints: each row has its header's number
    of columns. A table or a field added later is covered without a list to update."""

    @pytest.fixture
    def printed(
        self, report: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> str:
        queue = tmp_path / "q"
        runtime = queue / ".claude_task_runner"
        (runtime / "state").mkdir(parents=True)
        (queue / "todo").mkdir()
        (queue / "todo" / "a.yaml").write_text("id: a\n")
        (runtime / "supervisor.json").write_text(json.dumps(_tricky_snapshot()))
        # A status that is not one the runner knows, with a pipe: a row of the counts table.
        for name, status in (("1", "a|b"), ("2", "pending"), ("3", '"a | b"'), ("4", "x|y|z")):
            (runtime / "state" / f"{name}.yaml").write_text(f"task_id: {name}\nstatus: {status}\n")
        (runtime / "supervisor.log").write_text(
            f"2026-12-01T00:00:00Z no eligible tasks: {TRICKY}\n"
        )
        outputs = {
            "ACCOUNTS": _tricky_accounts(),
            "HOLDS": {**_tricky_holds(), "retrying": [{"deferred_reason": TRICKY}]},
            "SIDECARS": {"sidecars": [{"task_id": TRICKY, "sequence": 1, "outstanding": [TRICKY]}]},
        }
        for prefix, data in outputs.items():
            path = tmp_path / f"{prefix}.json"
            path.write_text(json.dumps(data))
            monkeypatch.setenv(f"RS_{prefix}_OUT", str(path))
            monkeypatch.setenv(f"RS_{prefix}_RC", "0")
        monkeypatch.setenv("RS_QUEUE", str(queue))
        monkeypatch.setenv("RS_NOW", "2026-12-01T00:10:00Z")
        monkeypatch.setenv("RS_PID_STATE", "alive")
        monkeypatch.setenv("RS_PID", "123")
        monkeypatch.setenv("RS_PSLINE", TRICKY)
        monkeypatch.setenv("RS_JOURNAL_STATE", "unavailable")
        assert report.main() == 0
        return capsys.readouterr().out

    def test_no_section_fell_over(self, printed: str) -> None:
        """A section that raises is replaced by one line and its tables are not drawn."""
        assert ": unavailable: " not in printed

    def test_each_table_row_has_its_headers_columns(self, printed: str) -> None:
        tables = _tables_of(printed)
        for header, rows in tables:
            assert rows, header
            for row in rows:
                assert _pipes_in(row) == _pipes_in(header), (header, row)
        # Every table the report draws is in the run (the drift bullet and the idle line are
        # not tables): the count would drop if a section stopped being reached.
        assert len(tables) == 10, [header for header, _ in tables]

    def test_the_hostile_values_reach_the_tables_flattened_and_escaped(self, printed: str) -> None:
        """Guards the test itself: a baseline that no longer feeds a table would pass the shape
        check with nothing in it."""
        reached = [
            header
            for header, rows in _tables_of(printed)
            if any(FLAT in row or "a\\|b" in row for row in rows)
        ]
        assert len(reached) == 10, reached

    def test_a_drift_bullet_is_one_line_whatever_the_account_and_message_hold(
        self, printed: str
    ) -> None:
        """The bullets that follow the per-account table carry the account name and its message."""
        assert f"- `{FLAT}`: {FLAT}" in printed.splitlines()

    def test_a_status_with_a_pipe_is_one_row_of_the_counts_table(self, printed: str) -> None:
        rows = [line for line in printed.splitlines() if "(unknown status)" in line]
        assert sorted(rows) == [
            "| state.a \\| b (unknown status) | 1 |",
            "| state.a\\|b (unknown status) | 1 |",
            "| state.x\\|y\\|z (unknown status) | 1 |",
        ]


class TestTheTablesTheReportDraws:
    def test_null_fields_of_the_supervisor_file_are_dashes_not_the_word_none(
        self, report: ModuleType, tmp_path: Path
    ) -> None:
        snapshot = {
            "state": "idle",
            "last_5h_util_pct": 12,
            "last_weekly_util_pct": 30,
            "in_flight": [],
            "since": None,
            "scheduled_wakeup_at": None,
            "last_5h_reset_at": None,
            "last_weekly_reset_at": None,
            "last_drift_message": "first line\nsecond | line",
        }
        out = report.supervisor_json_section(_facts(report, tmp_path, snapshot, None))
        assert "`None`" not in out
        assert "| scheduled_wakeup | `—` |\n" in out
        assert "| 5h reset_at | `—` |\n" in out
        assert "| weekly reset_at | `—` |\n" in out
        assert "| since | `—` |\n" in out
        assert "| drift | `first line second \\| line` |\n" in out

    def test_keys_the_supervisor_file_lacks_keep_the_markers_they_always_had(
        self, report: ModuleType, tmp_path: Path
    ) -> None:
        out = report.supervisor_json_section(_facts(report, tmp_path, {"state": "idle"}, None))
        assert "| scheduled_wakeup | `-` |\n" in out
        assert "| 5h reset_at | `?` |\n" in out
        assert "| weekly reset_at | `?` |\n" in out
        assert "| drift | `-` |\n" in out

    def test_a_multi_line_policy_error_is_one_row(self, report: ModuleType, tmp_path: Path) -> None:
        """A runner-account.toml that fails validation says so over several lines; each account
        is one row of the table, whatever its error looks like."""
        accounts = {
            "accounts": [
                {
                    "name": "work",
                    "max_concurrency": 2,
                    "dispatch_cap": 0,
                    "in_flight_count": 0,
                    "paused": False,
                    "policy_file": "/c/runner-account.toml",
                    "policy_error": "Invalid TOML in /c/runner-account.toml:\nExpected '=' | at line 3\n",
                },
                {"name": "home", "max_concurrency": 1},
            ]
        }
        out = report.accounts_section(_facts(report, tmp_path, None, accounts))
        rows = [line for line in out.splitlines() if line.startswith(("| work", "| home"))]
        assert len(rows) == 2
        assert rows[0].endswith(
            "| /c/runner-account.toml | Invalid TOML in /c/runner-account.toml: "
            "Expected '=' \\| at line 3 |"
        )
        assert rows[1].endswith("| — | — |")
