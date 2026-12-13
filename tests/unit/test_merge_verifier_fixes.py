"""The merge skill's verifiers: where they must agree with the steps they check.

Each case is one place a verifier disagreed with the union step or with its sibling verifiers,
so it reported a loss that was none, or passed one that was real.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from ._merge_skill_repo import (
    SKILL_DIR,
    consolidate,
    load_helper,
    new_repo,
    push_task_branch,
    run,
    run_helper,
    update_main,
)

REGISTER = "inst/references/covariate-columns.md"


class TestTheContributionsVerifierReadsItsFileArgument:
    """``--file`` is read the way the delegated checks read it."""

    @pytest.fixture
    def merged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: "# r\n"})
        push_task_branch(repo, "claude/a", {REGISTER: "# r\n\n`A_2020_a.R`\n"}, "Add A")
        consolidate(repo, ["origin/claude/a"], "consolidation")
        return repo

    def _verify(self, repo: Path, file: str) -> subprocess.CompletedProcess[str]:
        return run(
            SKILL_DIR / "verify_branch_contributions.sh",
            "--repo",
            repo,
            "--branch",
            "consolidation",
            "--file",
            file,
        )

    @pytest.mark.parametrize(
        ("file", "why"),
        [
            ("{repo}/.worktrees/consolidation/" + REGISTER, "is outside the repository"),
            ("inst/references/", "names a directory, not a file"),
            ("../covariate-columns.md", "is outside the repository"),
            (":(top)x.md", "starts with ':', which git reads as pathspec magic"),
            ("inst\\references\\x.md", "holds a backslash; a path in git's trees uses '/'"),
        ],
    )
    def test_a_path_the_other_checks_refuse_is_refused_here_too(
        self, merged: Path, file: str, why: str
    ) -> None:
        file = file.format(repo=merged)
        proc = self._verify(merged, file)
        assert (proc.returncode, proc.stdout) == (2, "")
        assert proc.stderr == f"ERROR: (verifier) --file {file!r}: {file!r} {why}\n"

    def test_a_dotted_path_to_the_file_is_checked_as_that_file(self, merged: Path) -> None:
        proc = self._verify(merged, "./" + REGISTER)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert (
            f"all per-branch *.R additions and brand-new ##/### canonical-section headers are present in {REGISTER}"
            in proc.stdout
        )

    def test_a_file_the_worktree_lacks_is_still_skipped(self, merged: Path) -> None:
        proc = self._verify(merged, "x.md")
        merged_file = merged / ".worktrees" / "consolidation" / "x.md"
        assert (proc.returncode, proc.stderr) == (0, "")
        assert (
            proc.stdout == f"    (verifier) merged file not present at {merged_file}; skipping.\n"
        )


class TestASectionNameIsOneThingInEveryScript:
    @pytest.mark.parametrize(
        ("line", "name"),
        [
            ("## New Section ", "New Section"),
            ("##  Two  spaces", "Two  spaces"),
            ("##\tTabbed", "Tabbed"),
            ("## Plain", "Plain"),
        ],
    )
    def test_the_header_check_strips_a_section_name(self, line: str, name: str) -> None:
        verify: ModuleType = load_helper("verify_section_headers")
        sections, _ = verify.extract_headers(f"# Title\n\n{line}\n\n### X\n")
        assert sections == {name}

    @pytest.mark.parametrize("line", ["## New Section ", "##  Two  spaces", "## Plain"])
    def test_the_header_check_names_a_section_as_the_restore_does(self, line: str) -> None:
        verify: ModuleType = load_helper("verify_section_headers")
        restore: ModuleType = load_helper("restore_dropped_sections")
        sections, _ = verify.extract_headers(f"{line}\n")
        restored = restore.SECTION_RE.match(line)
        assert restored is not None
        assert sections == {restored.group(1)}

    def test_a_third_level_heading_is_no_section(self) -> None:
        verify: ModuleType = load_helper("verify_section_headers")
        sections, names = verify.extract_headers("## A\n\n### B\n\n#### C\n")
        assert (sections, names) == ({"A"}, {"B"})


class TestABulletMarkerIsNoDifference:
    """The NEWS union counts ``- Add X.`` and ``* Add X.`` as one bullet; the line check must."""

    def test_the_line_rule_counts_either_marker_as_one(self) -> None:
        rl: ModuleType = load_helper("register_lines")
        block = rl.Block(["* Add Smith 2025 model."])
        assert block.holds("- Add Smith 2025 model.")
        assert block.holds("*   Add Smith 2025 model.")

    def test_the_indent_still_counts(self) -> None:
        rl: ModuleType = load_helper("register_lines")
        assert not rl.Block(["  * Sub-bullet."]).holds("- Sub-bullet.")
        assert not rl.Block(["- Parent."]).holds("  - Parent.")

    def test_a_rule_and_bold_text_are_not_markers(self) -> None:
        rl: ModuleType = load_helper("register_lines")
        assert rl._line("---") == "---"
        assert rl._line("**bold** text") == "**bold** text"

    def test_two_branches_adding_one_bullet_in_either_marker_are_not_a_loss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        news = "# development version\n\n- Add Base 2000 x model.\n"
        repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": news})
        for name, marker in (("a", "-"), ("b", "*")):
            bullet = f"{marker} Add Smith 2025 model."
            text = news.replace("\n\n", f"\n\n{bullet}\n", 1)
            push_task_branch(repo, f"claude/{name}", {"NEWS.md": text}, f"Add via {name}")
        consolidate(repo, ["origin/claude/a", "origin/claude/b"], "consolidation")
        union = run_helper("union_merge_news.py", "--repo", repo, "--branch", "consolidation")
        assert union.returncode == 0, union.stderr

        check = run_helper(
            "verify_added_lines.py",
            "--repo",
            repo,
            "--branch",
            "consolidation",
            "--file",
            "NEWS.md",
        )

        assert (check.returncode, check.stderr) == (0, ""), check.stdout


class TestASetAsideEntryWithNoNote:
    """A bare Example-models entry has no wording to look for in the hand-union report."""

    def _aside(self, *lines: str) -> object:
        verify: ModuleType = load_helper("verify_added_lines")
        return verify.SetAside("\n".join(lines))

    def test_a_line_that_gives_the_model_a_note_is_not_the_bare_entry(self) -> None:
        aside = self._aside("- **Example models:** `Smith_2025.R` (70 kg)")
        assert aside.has_entry("Smith_2025.R", "") is False

    @pytest.mark.parametrize(
        "line",
        [
            "- **Example models:** `Smith_2025.R`",
            "- **Example models:** `Smith_2025.R`, `B_2020_b.R` (b)",
            "- **Example models:** `Smith_2025.R`.",
            "  - `Smith_2025.R`",
        ],
    )
    def test_a_line_that_names_the_model_and_no_more_is(self, line: str) -> None:
        assert self._aside(line).has_entry("Smith_2025.R", "") is True

    def test_an_entry_with_a_note_is_still_found_by_its_note(self) -> None:
        aside = self._aside("````", "`Smith_2025.R` (70 kg)", "````")
        assert aside.has_entry("Smith_2025.R", "(70 kg)") is True
        assert aside.has_entry("Smith_2025.R", "(80 kg)") is False


class TestALongerAnnotationKeepsWhatTheBaseSaid:
    """The union keeps the longer of two notes for a model; the revert check agrees."""

    BLOCK = """\
# Covariate columns

## Exposure

### CAV (**canonical for average concentration**)

- **Example models:** {examples}.
- **Notes:** Base note.
"""

    def _world(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str, main: str
    ) -> Path:
        base = self.BLOCK.format(examples="`A_2020_a.R` (a)")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: base})
        push_task_branch(
            repo,
            "claude/s",
            {REGISTER: self.BLOCK.format(examples=f"`A_2020_a.R` (a), {branch}")},
            "Add Smith to CAV",
        )
        update_main(
            repo,
            {REGISTER: self.BLOCK.format(examples=f"`A_2020_a.R` (a), {main}")},
            "main adds Smith to CAV",
        )
        consolidate(repo, ["origin/claude/s"], "consolidation")
        return repo

    def _check(self, repo: Path) -> tuple[int, str]:
        proc = run_helper(
            "verify_no_base_reverts.py",
            "--repo",
            repo,
            "--branch",
            "consolidation",
            "--file",
            REGISTER,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_a_branchs_longer_note_for_the_model_main_annotated_is_no_revert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._world(
            tmp_path,
            monkeypatch,
            branch="`Smith_2020.R` (70 kg, allometric on CL)",
            main="`Smith_2020.R` (70 kg)",
        )
        code, out = self._check(repo)
        assert code == 0, out
        assert "OK" in out

    def test_a_note_that_says_something_else_is_still_a_revert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._world(
            tmp_path,
            monkeypatch,
            branch="`Smith_2020.R` (allometric on CL)",
            main="`Smith_2020.R` (70 kg)",
        )
        code, out = self._check(repo)
        assert code == 1, out
        assert re.search(r"missing Example-models annotation of `Smith_2020\.R`: 70 kg", out)
