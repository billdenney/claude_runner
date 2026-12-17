"""An ADR accepted ahead of its code is exempt from the docs gates, and only it is.

``_planned_adrs`` holds the rule; ``test_docs_cli_refs.py`` and
``test_docs_config_refs.py`` apply it. These tests pin the rule on synthetic
repositories, where the answer is known, and run the gates' own functions on
them, so that the exemption cannot widen (to an operator doc, to another ADR, to
the same text under an accepted Status) without a test failing. The last class
holds the real repository to the revisit dates.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from . import test_docs_cli_refs as cli_gate
from . import test_docs_config_refs as config_gate
from ._planned_adrs import (
    NOT_YET_IMPLEMENTED,
    PROPOSED,
    PlannedAdr,
    is_planned,
    overdue,
    overdue_report,
    planned_adrs,
)

PLANNED = f"{NOT_YET_IMPLEMENTED} (revisit by 2027-03-31)"
"""A Status line that exempts an ADR."""

PROPOSED_DATED = f"{PROPOSED} (revisit by 2027-03-31)"
"""The other Status line that exempts an ADR: a design under review."""

COMMAND = "claude-task-runner planned-widget frobnicate"
KEY = "[planned_widget].frobnicate_s"
"""A command and a key that no CLI or schema will define: the surface a planned
ADR names."""


def _adr_text(status: str) -> str:
    return (
        "# ADR-0900: A planned widget\n\n"
        "- **Date:** 2026-12-10\n"
        f"- **Status:** {status}\n\n"
        "## Decision\n\n"
        f"Run `{COMMAND}` and set `{KEY}` to 60.\n"
    )


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _adr(root: Path, status: str, number: str = "0900") -> Path:
    return _write(root, f"docs/decisions/{number}-widget.md", _adr_text(status))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository root that both docs gates read, holding one accepted ADR."""
    _adr(tmp_path, "accepted", number="0001")
    monkeypatch.setattr(cli_gate, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(config_gate, "REPO_ROOT", tmp_path)
    return tmp_path


class TestStatusParser:
    def test_a_dated_marker_exempts_the_adr(self, repo: Path) -> None:
        _adr(repo, PLANNED)
        assert planned_adrs(repo) == {
            "docs/decisions/0900-widget.md": PlannedAdr(
                "docs/decisions/0900-widget.md", date(2027, 3, 31), NOT_YET_IMPLEMENTED
            )
        }

    def test_a_dated_proposal_exempts_the_adr(self, repo: Path) -> None:
        _adr(repo, PROPOSED_DATED)
        assert planned_adrs(repo) == {
            "docs/decisions/0900-widget.md": PlannedAdr(
                "docs/decisions/0900-widget.md", date(2027, 3, 31), PROPOSED
            )
        }

    @pytest.mark.parametrize(
        "status",
        [
            "proposed",
            "Proposed (revisit by 2027-03-31)",
            "accepted",
            "superseded by ADR-0003",
            "deprecated; never implemented (see the 2026-09-25 update)",
            "accepted; amended by ADR-0015 (time-of-day modulation layered on top)",
            "Accepted; not yet implemented (revisit by 2027-03-31)",
        ],
    )
    def test_any_other_status_exempts_nothing(self, repo: Path, status: str) -> None:
        _adr(repo, status)
        assert planned_adrs(repo) == {}

    def test_the_marker_outside_the_header_exempts_nothing(self, repo: Path) -> None:
        _write(
            repo,
            "docs/decisions/0900-widget.md",
            _adr_text("accepted") + f"\n- **Status:** {PLANNED}\n",
        )
        assert planned_adrs(repo) == {}

    @pytest.mark.parametrize(
        "status",
        [
            NOT_YET_IMPLEMENTED,
            f"{NOT_YET_IMPLEMENTED} (revisit soon)",
            f"{NOT_YET_IMPLEMENTED} (revisit by 2027-3-31)",
            f"{NOT_YET_IMPLEMENTED}; phase 2 (revisit by 2027-03-31)",
            f"{NOT_YET_IMPLEMENTED} (revisit by 2027-03-31) and more",
            f"{PROPOSED} (revisit soon)",
            f"{PROPOSED}(revisit by 2027-03-31)",
            f"{PROPOSED}  (revisit by 2027-03-31)",
            f"{PROPOSED}; see the thread",
            f"{PROPOSED} (revisit by 2027-3-31)",
            f"{PROPOSED} (revisit by 2027-03-31) and more",
        ],
    )
    def test_a_marker_without_a_valid_revisit_date_fails_loud(
        self, repo: Path, status: str
    ) -> None:
        _adr(repo, status)
        with pytest.raises(ValueError, match=r"^docs/decisions/0900-widget\.md: the Status "):
            planned_adrs(repo)

    def test_a_revisit_date_that_is_not_a_day_fails_loud(self, repo: Path) -> None:
        _adr(repo, f"{NOT_YET_IMPLEMENTED} (revisit by 2027-02-30)")
        with pytest.raises(
            ValueError,
            match=r"^docs/decisions/0900-widget\.md: the revisit date '2027-02-30' is not a "
            r"calendar date$",
        ):
            planned_adrs(repo)

    def test_a_root_with_no_adr_fails_loud(self, tmp_path: Path) -> None:
        (tmp_path / "docs" / "decisions").mkdir(parents=True)
        with pytest.raises(FileNotFoundError, match="no ADR"):
            planned_adrs(tmp_path)

    def test_only_a_file_under_docs_decisions_can_be_planned(self, repo: Path) -> None:
        _write(repo, "docs/runbook.md", _adr_text(PLANNED))
        _write(repo, "docs/decisions/notes.md", _adr_text(PLANNED))
        assert planned_adrs(repo) == {}
        assert not is_planned("docs/runbook.md", repo)
        assert not is_planned("docs/decisions/notes.md", repo)


class TestGatesApplyTheRule:
    def test_the_planned_surface_is_what_the_gates_reject(self) -> None:
        # Without this the passes below could be vacuous: the command and the
        # key really are absent.
        assert cli_gate._check(("planned-widget", "frobnicate")) is not None
        assert not config_gate._is_known("planned_widget.frobnicate_s")

    def test_a_planned_adr_passes_both_gates(self, repo: Path) -> None:
        adr = _adr(repo, PLANNED)
        assert is_planned(adr.relative_to(repo).as_posix(), repo)
        assert cli_gate._rejected(adr) == []
        assert config_gate._unknown_refs(adr) == []

    def test_the_same_text_under_an_accepted_status_fails_both(self, repo: Path) -> None:
        adr = _adr(repo, "accepted")
        (cli_failure,) = cli_gate._rejected(adr)
        assert "planned-widget frobnicate" in cli_failure
        assert config_gate._unknown_refs(adr) == [f"  docs/decisions/0900-widget.md:8: {KEY}"]

    def test_the_gates_check_the_adr_again_once_its_status_changes(self, repo: Path) -> None:
        adr = _adr(repo, PLANNED)
        assert cli_gate._rejected(adr) == []
        _adr(repo, "accepted")
        assert cli_gate._rejected(adr) != []
        assert config_gate._unknown_refs(adr) != []

    @pytest.mark.parametrize(
        "rel",
        [
            "README.md",
            "docs/runbook.md",
            "docs/cheatsheet.md",
            "docs/architecture.md",
            "src/claude_task_runner/skills/runner-status/SKILL.md",
        ],
    )
    def test_an_operator_doc_naming_the_planned_surface_still_fails(
        self, repo: Path, rel: str
    ) -> None:
        # The ADR that names it is exempt; the doc that tells an operator to
        # run it is not.
        _adr(repo, PLANNED)
        doc = _write(repo, rel, f"Run `{COMMAND}` and set `{KEY}`.\n")
        assert not is_planned(rel, repo)
        (cli_failure,) = cli_gate._rejected(doc)
        assert f"{rel}:1: `{COMMAND}`" in cli_failure
        if rel.startswith("docs/"):
            assert config_gate._unknown_refs(doc) == [f"  {rel}:1: {KEY}"]

    def test_a_planned_status_in_an_operator_doc_does_not_exempt_it(self, repo: Path) -> None:
        doc = _write(
            repo,
            "docs/runbook.md",
            f"- **Status:** {PLANNED}\n\nRun `{COMMAND}` and set `{KEY}`.\n",
        )
        assert cli_gate._rejected(doc) != []
        assert config_gate._unknown_refs(doc) != []

    def test_another_adr_naming_the_planned_surface_still_fails(self, repo: Path) -> None:
        # Exemption is per ADR: a later ADR that names the command is held to
        # the CLI as before.
        _adr(repo, PLANNED)
        later = _adr(repo, "accepted", number="0901")
        assert cli_gate._rejected(later) != []
        assert config_gate._unknown_refs(later) != []


class TestRevisitDate:
    def test_a_planned_adr_is_overdue_only_after_its_date(self, repo: Path) -> None:
        _adr(repo, PLANNED)
        expected = PlannedAdr(
            "docs/decisions/0900-widget.md", date(2027, 3, 31), NOT_YET_IMPLEMENTED
        )
        assert overdue(date(2027, 3, 30), repo) == []
        assert overdue(date(2027, 3, 31), repo) == []
        assert overdue(date(2027, 4, 1), repo) == [expected]

    def test_an_accepted_adr_is_never_overdue(self, repo: Path) -> None:
        _adr(repo, "accepted")
        assert overdue(date(2099, 1, 1), repo) == []

    def test_the_report_names_the_adr_and_what_to_do(self, repo: Path) -> None:
        _adr(repo, PLANNED)
        report = overdue_report(overdue(date(2027, 4, 1), repo))
        assert report.splitlines()[0] == (
            "  docs/decisions/0900-widget.md: 'accepted; not yet implemented' with a "
            "revisit date of 2027-03-31, now past"
        )
        assert "set its Status to 'accepted'" in report
        assert "move the date and give the reason in the commit message" in report

    def test_an_overdue_proposal_is_reported_as_one(self, repo: Path) -> None:
        _adr(repo, PROPOSED_DATED)
        report = overdue_report(overdue(date(2027, 4, 1), repo))
        assert report.splitlines()[0] == (
            "  docs/decisions/0900-widget.md: 'proposed' with a revisit date of 2027-03-31, "
            "now past"
        )
        assert "accept it" in report and "or withdraw it" in report


class TestThisRepository:
    def test_no_planned_adr_is_past_its_revisit_date(self) -> None:
        # planned_adrs raises when the root holds no ADR and when a marker has
        # no valid date, so this also fails on either.
        late = overdue(datetime.now(UTC).date())
        assert not late, overdue_report(late)
