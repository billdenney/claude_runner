"""The one rule for an ADR whose interface the runner does not have yet.

An ADR normally lands together with its code, so the docs gates
(``test_docs_cli_refs.py``, ``test_docs_config_refs.py``) hold every command and
config key it names to the real CLI and the real schema. A design accepted ahead
of its code names a surface that does not exist, and neither gate had a way to
say so: ``DOCUMENTED_AS_ABSENT`` and ``RETIRED_KEYS`` are for a command that was
never built or a key that was retired, not one that is planned.

An ADR in ``docs/decisions/`` whose Status line reads::

    - **Status:** accepted; not yet implemented (revisit by YYYY-MM-DD)

is exempt from both gates, and only that ADR is. Every other document, the
runbook, the cheatsheet and the skills included, is still checked in full, so an
operator is never told to run a command that is not there. The exemption has
three ends built in:

* It lasts as long as the Status line says so. Editing the line to ``accepted``
  puts the ADR back under the gates, the same edit that builds the last of its
  surface (an ADR built in phases keeps the line until its last phase lands).
* The revisit date is required. A marker without a valid date fails loudly, and
  :func:`overdue` reports an ADR past its date so that the test fails until
  someone builds it or moves the date with a reason.
* Only an ADR file's header counts. The same words in the body of an ADR, or in
  any other file, exempt nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent.parent

NOT_YET_IMPLEMENTED = "accepted; not yet implemented"
"""The Status that exempts an ADR. The Status line carries it as
``<this> (revisit by YYYY-MM-DD)``, and the decisions index shows it as is."""

_DECISIONS = "docs/decisions"
_ADR_GLOB = "[0-9][0-9][0-9][0-9]-*.md"
_STATUS_LINE = re.compile(r"^- \*\*Status:\*\*\s*(.*?)\s*$")
_PLANNED_STATUS = re.compile(
    rf"^{re.escape(NOT_YET_IMPLEMENTED)} \(revisit by (\d{{4}}-\d{{2}}-\d{{2}})\)$"
)


@dataclass(frozen=True)
class PlannedAdr:
    """An ADR exempt from the docs gates, and the day it must be revisited by."""

    rel: str
    """Repo-relative path, ``docs/decisions/NNNN-<slug>.md``."""
    revisit_by: date


def _status(adr: Path) -> str | None:
    """The text of the Status line in the ADR's header, the lines before its first ``## `` heading."""
    with adr.open(encoding="utf-8") as lines:
        for line in lines:
            if line.startswith("## "):
                return None
            match = _STATUS_LINE.match(line.rstrip("\n"))
            if match is not None:
                return match.group(1)
    return None


def planned_adrs(root: Path = REPO_ROOT) -> dict[str, PlannedAdr]:
    """Every ADR under ``root`` whose Status exempts it, keyed by repo-relative path.

    An ADR whose Status merely starts like the marker but is not exactly the
    marker with a calendar date raises ``ValueError`` naming it: a typo must not
    quietly leave an ADR exempt for good, or quietly end its exemption. A
    ``root`` with no ADR at all raises ``FileNotFoundError``, so a wrong root
    cannot make every ADR look checked.
    """
    adrs = sorted((root / _DECISIONS).glob(_ADR_GLOB))
    if not adrs:
        raise FileNotFoundError(f"no ADR ({_DECISIONS}/{_ADR_GLOB}) under {root}")
    planned: dict[str, PlannedAdr] = {}
    for adr in adrs:
        status = _status(adr)
        if status is None or not status.startswith(NOT_YET_IMPLEMENTED):
            continue
        rel = adr.relative_to(root).as_posix()
        match = _PLANNED_STATUS.match(status)
        if match is None:
            raise ValueError(
                f"{rel}: the Status {status!r} starts with {NOT_YET_IMPLEMENTED!r} but is not "
                f"exactly '{NOT_YET_IMPLEMENTED} (revisit by YYYY-MM-DD)'"
            )
        try:
            revisit_by = date.fromisoformat(match.group(1))
        except ValueError:
            raise ValueError(
                f"{rel}: the revisit date {match.group(1)!r} is not a calendar date"
            ) from None
        planned[rel] = PlannedAdr(rel, revisit_by)
    return planned


def is_planned(rel: str, root: Path = REPO_ROOT) -> bool:
    """Whether the file at repo-relative ``rel`` is an ADR exempt from the docs gates."""
    return rel.startswith(f"{_DECISIONS}/") and rel in planned_adrs(root)


def overdue(today: date, root: Path = REPO_ROOT) -> list[PlannedAdr]:
    """The exempt ADRs whose revisit date is before ``today``, in path order."""
    return [adr for adr in planned_adrs(root).values() if adr.revisit_by < today]


def overdue_report(adrs: list[PlannedAdr]) -> str:
    """What the failing test says about ``adrs``, and what to do about each."""
    return "\n".join(
        f"  {adr.rel}: '{NOT_YET_IMPLEMENTED}' with a revisit date of {adr.revisit_by}, now past"
        for adr in adrs
    ) + (
        "\nBuild the rest of the ADR and set its Status to 'accepted', or move the date and "
        "give the reason in the commit message."
    )
