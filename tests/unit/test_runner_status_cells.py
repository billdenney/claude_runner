"""The runner-status report: what it reads from a state file, and how it writes table cells.

report.py is a standalone script (it runs under the system python3), so it is imported from its file.
"""

from __future__ import annotations

import importlib.util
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

    @pytest.mark.parametrize("text", ["task_id: t\n", "status:\n", "status: # nothing\n", ""])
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
