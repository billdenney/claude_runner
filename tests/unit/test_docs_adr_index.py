"""Every ADR has a row in the decisions index, and every row has an ADR.

``docs/decisions/README.md`` is the table a reader scans to find a
decision, and all that kept it current was one sentence of prose: copy
the template into the next-numbered file "and add a row to the index".
ADR-0033 landed on 2026-09-04 without its row, so the index silently
stopped at 0032 for three weeks. This test is that sentence, enforced.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from ._planned_adrs import MARKERS, NOT_YET_IMPLEMENTED, PROPOSED, PlannedAdr, planned_adrs

REPO_ROOT = Path(__file__).parent.parent.parent
DECISIONS_DIR = REPO_ROOT / "docs" / "decisions"
INDEX = DECISIONS_DIR / "README.md"

_ROW_NUMBER = re.compile(r"^\|\s*(\d{4})\s*\|")
"""The ADR number in an index row's first cell: ``| 0033 | <title> | ...``."""


def _index_entries(text: str) -> list[tuple[str, str]]:
    """``(number, status)`` from the body rows of the ``## Index`` table, in order.

    Fails loud rather than returning less: a missing ``## Index`` section
    raises, and so does a body row whose first cell is not a four-digit
    number or that lacks the Status cell -- a row the parser cannot read must
    fail the gate, not quietly drop out of it.
    """
    lines = text.splitlines()
    if "## Index" not in lines:
        raise ValueError("the ADR index has no '## Index' section")
    table: list[str] = []
    for line in lines[lines.index("## Index") + 1 :]:
        if line.startswith("## "):
            break
        if line.startswith("|"):
            table.append(line)
    entries: list[tuple[str, str]] = []
    # A GFM table is a header row and a delimiter row, then the body.
    for row in table[2:]:
        match = _ROW_NUMBER.match(row)
        if match is None:
            raise ValueError(f"ADR index row has no four-digit number: {row!r}")
        cells = row.split("|")
        # ["", number, title, status, date, ""]: a title never holds a pipe.
        if len(cells) != 6:
            raise ValueError(f"ADR index row does not have four cells: {row!r}")
        entries.append((match.group(1), cells[3].strip()))
    return entries


def _exempt_mismatches(entries: list[tuple[str, str]], planned: dict[str, PlannedAdr]) -> list[str]:
    """Where the index and the ADR headers disagree about an exempt Status.

    An index row that carries a marker must show its ADR's Status exactly, and
    every exempt ADR's row must show it: the index is what a reader scans to see
    which ADRs the docs gates skip, and under which Status.
    """
    in_index = {
        number: status
        for number, status in entries
        if any(status.startswith(marker) and status != PROPOSED for marker in MARKERS)
    }
    in_adrs = {Path(rel).name[:4]: adr.status for rel, adr in planned.items()}
    return [
        f"{number}: index {in_index.get(number, '(not exempt)')!r}, "
        f"ADR {in_adrs.get(number, '(not exempt)')!r}"
        for number in sorted(in_index.keys() | in_adrs.keys())
        if in_index.get(number) != in_adrs.get(number)
    ]


def _index_numbers(text: str) -> list[str]:
    """ADR numbers from the body rows of the ``## Index`` table, in order."""
    return [number for number, _ in _index_entries(text)]


def _adr_files() -> list[Path]:
    return sorted(DECISIONS_DIR.glob("[0-9][0-9][0-9][0-9]-*.md"))


def _number(adr: Path) -> str:
    return adr.name[:4]


_SAMPLE_INDEX = """\
# Architecture Decision Records (ADRs)

## Index

| # | Title | Status | Date |
|---|-------|--------|------|
| 0001 | First | accepted | 2026-05-03 |
| 0002 | Second | superseded by ADR-0003 | 2026-05-13 |
| 0003 | Third | accepted; not yet implemented | 2026-12-10 |

## Template

| # | Title |
|---|-------|
| 0099 | a table outside the index |
"""


class TestIndexParser:
    """The row parser itself -- one that finds nothing would pass everything."""

    def test_reads_only_the_body_rows_of_the_index_table(self) -> None:
        # Header and delimiter rows are skipped, and so is the table
        # under the next section.
        assert _index_numbers(_SAMPLE_INDEX) == ["0001", "0002", "0003"]

    def test_reads_the_status_cell_of_each_row(self) -> None:
        assert _index_entries(_SAMPLE_INDEX) == [
            ("0001", "accepted"),
            ("0002", "superseded by ADR-0003"),
            ("0003", NOT_YET_IMPLEMENTED),
        ]

    def test_a_row_without_a_status_cell_fails_loud(self) -> None:
        with pytest.raises(ValueError, match=r"does not have four cells: '\| 0001 \| First \|'"):
            _index_entries(
                _SAMPLE_INDEX.replace(
                    "| 0001 | First | accepted | 2026-05-03 |", "| 0001 | First |"
                )
            )

    def test_unreadable_row_fails_loud(self) -> None:
        with pytest.raises(ValueError, match=r"\| 002 \|"):
            _index_numbers(_SAMPLE_INDEX.replace("| 0002 |", "| 002 |"))

    def test_missing_index_section_fails_loud(self) -> None:
        with pytest.raises(ValueError, match=r"^the ADR index has no '## Index' section$"):
            _index_numbers(_SAMPLE_INDEX.replace("## Index", "## Decisions"))


class TestIndexMatchesDecisions:
    def test_both_sides_find_the_first_adr(self) -> None:
        # Guards the suite: if either side came back empty, every check
        # below would pass on nothing. ADRs are append-only, so ADR-0001
        # is a known answer on both sides.
        assert "0001" in _index_numbers(INDEX.read_text())
        assert DECISIONS_DIR / "0001-full-rewrite-vs-wrap.md" in _adr_files()

    def test_every_adr_has_an_index_row(self) -> None:
        indexed = set(_index_numbers(INDEX.read_text()))
        missing = [adr for adr in _adr_files() if _number(adr) not in indexed]
        assert not missing, (
            "ADR(s) with no row in docs/decisions/README.md. Add one per ADR,\n"
            "taking the title, status and date from the ADR's header:\n"
            + "\n".join(f"  {adr.relative_to(REPO_ROOT)}" for adr in missing)
        )

    def test_every_index_row_has_an_adr(self) -> None:
        on_disk = {_number(adr) for adr in _adr_files()}
        orphans = [n for n in _index_numbers(INDEX.read_text()) if n not in on_disk]
        assert not orphans, (
            "docs/decisions/README.md has row(s) for ADR number(s) with no "
            f"docs/decisions/NNNN-<slug>.md file: {orphans}"
        )

    def test_no_number_is_used_twice(self) -> None:
        rows = Counter(_index_numbers(INDEX.read_text()))
        files = Counter(_number(adr) for adr in _adr_files())
        twice_rows = sorted(n for n, count in rows.items() if count > 1)
        twice_files = sorted(n for n, count in files.items() if count > 1)
        assert (twice_rows, twice_files) == ([], []), (
            f"ADR number(s) used twice -- index rows: {twice_rows}; files: "
            f"{twice_files}. Two branches can each claim the next free "
            "number; renumber one of them."
        )

    def test_the_index_marks_exactly_the_exempt_adrs(self) -> None:
        # The Status line of the ADR is what exempts it from the docs gates
        # (see _planned_adrs); the index is what a reader scans, so the two
        # must agree in both directions.
        mismatches = _exempt_mismatches(_index_entries(INDEX.read_text()), planned_adrs(REPO_ROOT))
        assert not mismatches, (
            "docs/decisions/README.md and the ADR headers disagree about a "
            f"'{NOT_YET_IMPLEMENTED} (revisit by ...)' or '{PROPOSED} (revisit by ...)' "
            "Status:\n  " + "\n  ".join(mismatches)
        )

    @pytest.mark.parametrize(
        ("row", "adr", "expected"),
        [
            ("proposed (revisit by 2027-03-31)", (PROPOSED, date(2027, 3, 31)), []),
            (
                "accepted; not yet implemented (revisit by 2027-03-31)",
                (NOT_YET_IMPLEMENTED, date(2027, 3, 31)),
                [],
            ),
            ("proposed", None, []),
            (
                "proposed",
                (PROPOSED, date(2027, 3, 31)),
                ["0900: index '(not exempt)', ADR 'proposed (revisit by 2027-03-31)'"],
            ),
            (
                "proposed (revisit by 2027-03-31)",
                None,
                ["0900: index 'proposed (revisit by 2027-03-31)', ADR '(not exempt)'"],
            ),
            (
                "accepted; not yet implemented (revisit by 2027-03-31)",
                (PROPOSED, date(2027, 3, 31)),
                [
                    "0900: index 'accepted; not yet implemented (revisit by 2027-03-31)', "
                    "ADR 'proposed (revisit by 2027-03-31)'"
                ],
            ),
            (
                "proposed (revisit by 2027-04-30)",
                (PROPOSED, date(2027, 3, 31)),
                [
                    "0900: index 'proposed (revisit by 2027-04-30)', "
                    "ADR 'proposed (revisit by 2027-03-31)'"
                ],
            ),
        ],
    )
    def test_the_index_check_sees_each_disagreement(
        self, row: str, adr: tuple[str, date] | None, expected: list[str]
    ) -> None:
        rel = "docs/decisions/0900-widget.md"
        planned = {} if adr is None else {rel: PlannedAdr(rel, adr[1], adr[0])}
        assert _exempt_mismatches([("0900", row)], planned) == expected

    def test_every_decision_file_is_numbered(self) -> None:
        # The checks above see only NNNN-<slug>.md files; an ADR named any
        # other way would escape every one of them.
        numbered = set(_adr_files())
        stray = sorted(
            doc.name for doc in DECISIONS_DIR.glob("*.md") if doc != INDEX and doc not in numbered
        )
        assert not stray, (
            f"docs/decisions/ file(s) not named NNNN-<slug>.md, so the index "
            f"checks cannot see them: {stray}"
        )
