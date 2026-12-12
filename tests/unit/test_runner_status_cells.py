"""The runner-status report: what it reads from a state file, and how it writes table cells.

report.py is a standalone script (it runs under the system python3), so it is imported from its file.
"""

from __future__ import annotations

import importlib.util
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
        "last_5h_util_pct": TRICKY,
        "last_weekly_util_pct": TRICKY,
        "in_flight": [{"account": "a", "task_id": TRICKY}],
        "since": TRICKY,
        "scheduled_wakeup_at": TRICKY,
        "last_5h_reset_at": TRICKY,
        "last_weekly_reset_at": TRICKY,
        "last_drift_message": TRICKY,
        "accounts": {
            TRICKY: {
                "state": TRICKY,
                "last_5h_util_pct": TRICKY,
                "last_weekly_util_pct": TRICKY,
                "target_concurrency": TRICKY,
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
                "max_concurrency": TRICKY,
                "dispatch_cap": TRICKY,
                "in_flight_count": TRICKY,
                "paused": True,
                "policy_file": TRICKY,
                "policy_error": TRICKY,
                "weekly_catch_up_at": None,
            }
        ]
    }


def _tricky_holds() -> dict:
    return {
        "eligible": {"count": TRICKY, "by_status": {TRICKY: TRICKY}},
        "held": {TRICKY: TRICKY},
        "completed": TRICKY,
        "todo_tasks": TRICKY,
        "parked_workers": [
            {
                "task_id": TRICKY,
                "pid": TRICKY,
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


class TestEveryTableKeepsItsShapeWhateverItsFieldsHold:
    """Each table row has the columns of its header, however long the lines in a field are, and
    however many ``|`` and line breaks. Every field the tables interpolate holds the same hostile
    value, so a cell that is written without ``_cell`` splits its row or adds a column."""

    def _tables(self, report: ModuleType, tmp_path: Path) -> dict[str, list[str]]:
        facts = SimpleNamespace(
            runtime=tmp_path,
            snapshot=_tricky_snapshot(),
            snapshot_error=None,
            saved_at=None,
            accounts=report.CommandResult(_tricky_accounts(), None),
            holds=report.CommandResult(_tricky_holds(), None),
        )
        sections = {
            "supervisor.json": report.supervisor_json_section(facts),
            "accounts": report.accounts_section(facts),
            "per-account": report.per_account_section(facts),
            "holds": report.holds_section(facts),
        }
        return {name: text.splitlines() for name, text in sections.items()}

    def test_each_table_row_has_its_headers_columns(
        self, report: ModuleType, tmp_path: Path
    ) -> None:
        tables = 0
        for name, lines in self._tables(report, tmp_path).items():
            index = 0
            while index < len(lines):
                if not (lines[index].startswith("|") and index + 1 < len(lines)):
                    index += 1
                    continue
                header, divider = lines[index], lines[index + 1]
                assert re.fullmatch(r"\|[-:| ]+\|", divider), (name, header)
                tables += 1
                columns = _pipes_in(header)
                assert _pipes_in(divider) == columns, (name, header)
                index += 2
                while index < len(lines) and lines[index].startswith("|"):
                    assert _pipes_in(lines[index]) == columns, (name, header, lines[index])
                    index += 1
        assert tables == 9

    def test_every_hostile_field_appears_once_flattened_and_escaped(
        self, report: ModuleType, tmp_path: Path
    ) -> None:
        """The value itself must not be lost on the way: it is in the cell, on one line."""
        for name, lines in self._tables(report, tmp_path).items():
            rows = [line for line in lines if line.startswith("|") and FLAT in line]
            assert rows, name
            assert not any(TRICKY.split("\n")[1] in line for line in lines), name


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
