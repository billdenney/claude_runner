"""Run every runner-merge-claude-branches helper script, and pin how each fails.

The skill's scripts ship in the wheel, and Claude Code agents run them through
bash, python3 or Rscript; merge_branches.sh also runs
verify_branch_contributions.sh itself. None of them is imported by the
package, so a script that no test runs can break without anything going red.
Each gets a syntax or ``--help`` run here, plus cheap known-answer cases:

* ``merge_branches.sh --dry-run`` surveys the task branches and stops before it
  creates a worktree. Full runs skip the R steps they cannot do without an R
  package (``--skip-r-regen --skip-check``) and ``--skip-push``, and stand a
  stub in for the vignette validator, so every repair and verify step runs.
* The verifiers and repair scripts run against the loss they exist for: two
  task branches each add a model to the same Example-models line and append a
  canonical block at the same place, and the second ``-X theirs`` merge keeps
  only the second branch's side of both. The first branch's model and its
  whole ``### HT`` block vanish.
* Every input that cannot be right -- a ref that does not resolve, no worktree,
  a pattern matching nothing, a missing tool -- is an error with its own exit
  code, never a silent pass: a check that checks nothing reports success.
* ``verify_vignettes_parallel.R`` needs R, which CI does not install. It is
  parse-checked and run only where Rscript is on PATH, and renders only where
  nlmixr2lib and rxode2 are installed too. Its r-universe query reads a file
  or is switched off, so no test reaches the network.

* Every repair and verify helper reads only the merge set (merge_set.py): a
  branch the pattern matches but the consolidation did not merge contributes
  nothing and is never reported missing, and a branch whose tip moved on after
  the merge contributes only the part that was merged.

restore_dropped_sections.py, union_merge_news.py and verify_no_base_reverts.py
have their own modules for their logic; here they get their CLI, fail-loud and
``--extra-ref`` cases.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ._git_world import git
from ._merge_skill_repo import (
    SKILL_DIR,
    commit,
    consolidate,
    load_helper,
    new_repo,
    push_more,
    push_task_branch,
    run,
    run_helper,
    update_main,
)

MERGE_BRANCHES = SKILL_DIR / "merge_branches.sh"
VERIFY_CONTRIBUTIONS = SKILL_DIR / "verify_branch_contributions.sh"
VIGNETTES_R = SKILL_DIR / "verify_vignettes_parallel.R"

REGISTER = "inst/references/covariate-columns.md"  # merge_branches.sh's default --union-file
CONSOLIDATION = "consolidation"

BASE_REGISTER = """\
# Covariate columns

## Body size

### WT (**canonical for body weight**)

- **Example models:** `Base_2000_x.R` (base model).
"""
HT_BLOCK = "\n### HT (**canonical for height**)\n\n- **Example models:** `A_2020_a.R` (height).\n"
BMI_BLOCK = (
    "\n### BMI (**canonical for body-mass index**)\n\n- **Example models:** `B_2021_b.R` (bmi).\n"
)


def _with_models(*entries: str) -> str:
    """BASE_REGISTER with ``entries`` appended to the WT Example-models line."""
    return BASE_REGISTER.replace("(base model).", ", ".join(["(base model)", *entries]) + ".")


A_ENTRY = "`A_2020_a.R` (a note)"
B_ENTRY = "`B_2021_b.R` (b note)"
REGISTER_A = _with_models(A_ENTRY) + HT_BLOCK
REGISTER_B = _with_models(B_ENTRY) + BMI_BLOCK
# What the repair steps, in merge_branches.sh's order, make of REGISTER_B.
REPAIRED = _with_models(B_ENTRY, A_ENTRY) + BMI_BLOCK + HT_BLOCK

SECTION_REPORT = (
    "\n"
    "ERROR: (section-verifier) 1 branch(es) have new section headers missing from"
    f" {REGISTER}:\n"
    "    claude/a: ### HT\n"
)
PLACEMENT_REPORT = (
    "\n"
    "ERROR: (placement) 2 (canonical, model) pair(s) a branch recorded are NOT filed under"
    f" that canonical in {REGISTER}:\n"
    "    HT  <-  A_2020_a.R   (from claude/a)\n"
    "    WT  <-  A_2020_a.R   (from claude/a)\n"
    "\n"
    "    Usually two branches registered the same canonical from mains lacking each\n"
    "    other's copy, and -X theirs kept one entry. Union the surviving entry's\n"
    "    Source-aliases and Example-models with the dropped one's, keeping ONE block.\n"
)
VERIFIER_OK = (
    "    (placement) OK — every (canonical, model) pair and source alias a branch recorded is"
    f" still filed under that canonical in {REGISTER}\n"
    "    (verifier) OK — all per-branch *.R additions and brand-new ##/### canonical-section"
    f" headers are present in {REGISTER}\n"
)

# Stand-ins for verify_vignettes_parallel.R, which needs an R package to render.
DYING_VALIDATOR = '#!/bin/bash\necho "there is no package called callr" >&2\nexit 2\n'
PASSING_VALIDATOR = """\
#!/bin/bash
# Records one rendered vignette, as verify_vignettes_parallel.R does.
while [[ $# -gt 0 ]]; do [[ "$1" == --results ]] && results="$2"; shift; done
echo '{"ok":true,"file":"x.Rmd"}' > "$results"
echo "SUMMARY: 1 ok / 0 failed / 1 total"
"""
# The tools the scripts call, for building a PATH that lacks one of them.
TOOLS = (
    "Rscript",
    "awk",
    "bash",
    "cat",
    "date",
    "dirname",
    "env",
    "git",
    "grep",
    "head",
    "mkdir",
    "nproc",
    "python3",
    "rm",
    "sed",
    "sh",
    "sort",
    "tail",
    "tee",
    "tr",
    "wc",
)


def _survey_rows(stdout: str) -> list[tuple[str, str, str, str]]:
    """(branch, ahead, files, subject) for each branch merge_branches.sh surveyed."""
    return re.findall(r"^ {6}(\S+) +ahead=(\d+)  files=(\d+)  (.*)$", stdout, re.MULTILINE)


def _build_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone whose origin carries main and three ``claude/*`` task branches.

    ``claude/merged`` is already folded into main, so a survey must leave it
    out. ``claude/a`` and ``claude/b`` fork from that main, so each is one
    commit ahead and changes exactly the two files it pushed.
    """
    repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER})
    git(repo, "checkout", "-q", "-b", "claude/merged")
    commit(repo, {"inst/modeldb/M_2019_m.R": "# M\n"}, "Add M 2019 model")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "claude/merged")
    git(repo, "push", "-q", "origin", "main", "claude/merged")
    push_task_branch(
        repo,
        "claude/a",
        {REGISTER: REGISTER_A, "inst/modeldb/A_2020_a.R": "# A\n"},
        "Add A 2020 model",
    )
    push_task_branch(
        repo,
        "claude/b",
        {REGISTER: REGISTER_B, "inst/modeldb/B_2021_b.R": "# B\n"},
        "Add B 2021 model",
    )
    return repo


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _build_repo(tmp_path, monkeypatch)


@pytest.fixture
def worktree(repo: Path) -> Path:
    """The consolidation worktree after folding in claude/a, then claude/b."""
    wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], CONSOLIDATION)
    assert (wt / REGISTER).read_text() == REGISTER_B, "the fixture did not reproduce the loss"
    return wt


@pytest.fixture(scope="module")
def shared_repo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """One consolidated repo for the tests that only read it.

    ``parked`` is a branch with no worktree, and nothing is checked out of it.
    ``nothing`` has a worktree but merged no branch at all.
    """
    with pytest.MonkeyPatch.context() as mp:
        repo = _build_repo(tmp_path_factory.mktemp("shared"), mp)
        consolidate(repo, ["origin/claude/a", "origin/claude/b"], CONSOLIDATION)
        consolidate(repo, [], "nothing")
        git(repo, "branch", "parked")
        yield repo


def _verifier_args(repo: Path) -> list[str | Path]:
    return ["--repo", repo, "--branch", CONSOLIDATION, "--file", REGISTER]


def _bin_dir(tmp_path: Path, name: str, scripts: dict[str, str]) -> Path:
    bin_dir = tmp_path / name
    bin_dir.mkdir()
    for tool, text in scripts.items():
        (bin_dir / tool).write_text(text)
        (bin_dir / tool).chmod(0o755)
    return bin_dir


def _env_with_first(bin_dir: Path) -> dict[str, str]:
    """The current environment with ``bin_dir`` first on PATH."""
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def _env_without(tmp_path: Path, missing: str) -> dict[str, str]:
    """An environment whose PATH has every tool in TOOLS but ``missing``."""
    bin_dir = tmp_path / f"bin-without-{missing}"
    bin_dir.mkdir()
    for tool in TOOLS:
        found = shutil.which(tool)
        if tool != missing and found is not None:
            (bin_dir / tool).symlink_to(found)
    return {**os.environ, "PATH": str(bin_dir)}


def _parsed_flags(script: Path) -> set[str]:
    """Every flag the script's argument loop accepts, read from its case arms."""
    arms = re.findall(r"^\s+((?:-{1,2}[a-z][a-z-]*\|?)+)\)", script.read_text(), re.MULTILINE)
    return {flag for arm in arms for flag in arm.split("|") if flag}


@pytest.mark.parametrize("script", [MERGE_BRANCHES, VERIFY_CONTRIBUTIONS], ids=lambda p: p.name)
def test_help_documents_every_flag_the_script_parses(script: Path) -> None:
    """merge_branches.sh's help once stopped at a hard-coded line 60.

    It never showed --dry-run, --yes or the exit codes, and --register-file was
    never in it. verify_branch_contributions.sh's help ran one line too far and
    printed ``set -euo pipefail``.
    """
    proc = run("bash", script, "--help")
    assert (proc.returncode, proc.stderr) == (0, "")
    flags = _parsed_flags(script)
    assert "--help" in flags, "the argument loop was not found"
    undocumented = [
        flag
        for flag in sorted(flags)
        if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", proc.stdout)
    ]
    assert undocumented == []
    assert not re.search(r"^set ", proc.stdout, re.MULTILINE)


class TestMergeBranches:
    def test_parses(self) -> None:
        proc = run("bash", "-n", MERGE_BRANCHES)
        assert (proc.returncode, proc.stderr) == (0, "")

    def test_help_prints_the_whole_header(self) -> None:
        proc = run("bash", MERGE_BRANCHES, "--help")
        assert (proc.returncode, proc.stderr) == (0, "")
        assert proc.stdout.startswith(
            "Consolidate per-task claude/* branches into one review-ready branch.\n"
        )
        assert "\nUsage:\n  merge_branches.sh [OPTIONS]\n" in proc.stdout
        assert proc.stdout.endswith(
            "  9  a hand union is needed: a repair set wording aside, or the verifier or\n"
            "     the line check reported a contribution missing, and every step but the\n"
            "     push ran; the message names the worktree, the report of what the\n"
            "     register lacks, and the --finish command to run once the hand union is\n"
            "     committed. --finish also exits 9 while that report holds anything and\n"
            "     --hand-union-done is not given, or while the verifier or the line check\n"
            "     it runs still reports a loss and --accept-verifier-losses or\n"
            "     --accept-line-losses is not given. --fold-in exits 9 before merging\n"
            "     while the round before left a report no --hand-union-done confirmed.\n"
            " 10  the source-tree tests failed; the message names the full log, in the\n"
            "     worktree's git directory, and the --finish command that runs them again\n"
        )

    def test_unknown_argument_exits_2(self) -> None:
        proc = run("bash", MERGE_BRANCHES, "--no-such-flag")
        assert (proc.returncode, proc.stderr) == (2, "unknown arg: --no-such-flag\n")

    @pytest.mark.parametrize(
        ("flag", "value", "shown"),
        [
            ("--union-file", "inst/references/co\tmp.md", "$'inst/references/co\\tmp.md'"),
            ("--register-file", "inst/references/co\nmp.md", "$'inst/references/co\\nmp.md'"),
            ("--base", "origin/ma\tin", "$'origin/ma\\tin'"),
            ("--pattern", "origin/claude/\n*", "$'origin/claude/\\n*'"),
        ],
        ids=["union-file-tab", "register-file-newline", "base-tab", "pattern-newline"],
    )
    def test_a_tab_or_newline_in_an_input_exits_2(self, flag: str, value: str, shown: str) -> None:
        """Each input is one line of the recorded inputs, its fields split by
        tabs: a tab or a newline would cut it short there, and --finish would
        check a truncated path."""
        proc = run("bash", MERGE_BRANCHES, flag, value)
        assert (proc.returncode, proc.stderr) == (
            2,
            f"ERROR: {flag} {shown} holds a tab or a newline\n",
        )

    def test_flag_without_a_value_exits_2(self) -> None:
        proc = run("bash", MERGE_BRANCHES, "--repo")
        assert (proc.returncode, proc.stderr) == (2, "ERROR: --repo needs a value\n")

    def test_non_numeric_vignette_jobs_exits_2(self) -> None:
        proc = run("bash", MERGE_BRANCHES, "--vignette-jobs", "abc")
        assert (proc.returncode, proc.stderr) == (
            2,
            "ERROR: --vignette-jobs must be a positive integer, not 'abc'\n",
        )

    def test_dry_run_surveys_the_unmerged_branches_and_stops(self, repo: Path) -> None:
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
        assert "    found 2 unmerged branch(es):\n" in proc.stdout
        assert _survey_rows(proc.stdout) == [
            ("claude/a", "1", "2", "Add A 2020 model"),
            ("claude/b", "1", "2", "Add B 2021 model"),
        ]
        assert proc.stdout.endswith("\n==> Dry-run; stopping before worktree creation.\n")
        # Nothing was created: no worktree, no consolidation branch.
        assert not (repo / ".worktrees").exists()
        listing = git(repo, "worktree", "list", "--porcelain").splitlines()
        assert len([line for line in listing if line.startswith("worktree ")]) == 1
        branches = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
        assert set(branches) == {"main", "claude/merged", "claude/a", "claude/b"}

    def test_survey_counts_only_the_files_a_branch_changed(self, repo: Path) -> None:
        """Main moving on after the fork must not add main's files to the count."""
        commit(repo, {"inst/other.txt": "later\n"}, "main moves on")
        git(repo, "push", "-q", "origin", "main")
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert proc.returncode == 0, proc.stderr
        assert [row[:3] for row in _survey_rows(proc.stdout)] == [
            ("claude/a", "1", "2"),
            ("claude/b", "1", "2"),
        ]

    def test_dry_run_aborts_when_two_branches_add_one_path_differently(self, repo: Path) -> None:
        """-X theirs would keep only the last one merged, so the survey stops.

        claude/c and claude/e add the same bytes, which is not a collision on
        its own; claude/d adds different ones. Excluding claude/d, the remedy
        the error names, lets the survey through.
        """
        model = "inst/modeldb/Wang_2019_tacrolimus.R"
        added = {"c": "# paper one\n", "d": "# paper two\n", "e": "# paper one\n"}
        for branch, text in added.items():
            push_task_branch(repo, f"claude/{branch}", {model: text}, f"Add Wang 2019 ({branch})")

        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert proc.returncode == 4, proc.stdout
        assert proc.stderr == (
            "ERROR: the same new path is added with different content by more than one branch:\n"
            f"    {model}  <-  origin/claude/c origin/claude/d origin/claude/e\n"
            "    -X theirs would keep only the last one merged. Reletter one branch's files or"
            " --exclude-ref one of them, then re-run.\n"
        )

        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--dry-run",
            "--exclude-ref",
            "origin/claude/d",
            "--exclude-ref",
            "origin/claude/gone",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert proc.stderr == (
            "WARNING: --exclude-ref 'origin/claude/gone' matched no candidate branch\n"
        )
        assert "    excluding origin/claude/d (--exclude-ref)\n" in proc.stdout
        assert [row[0] for row in _survey_rows(proc.stdout)] == [
            "claude/a",
            "claude/b",
            "claude/c",
            "claude/e",
        ]
        assert proc.stdout.endswith("\n==> Dry-run; stopping before worktree creation.\n")

    def test_dry_run_aborts_when_a_branch_adds_a_path_main_has_with_other_content(
        self, repo: Path
    ) -> None:
        """main gained two models after claude/c and claude/s forked: a PR
        merged meanwhile, or a branch squash-merged and edited on main.
        claude/c's copy of its model differs, so -X theirs would replace
        main's; claude/s's is the same bytes, which is no collision."""
        model = "inst/modeldb/Ito_2020_x.R"
        same = "inst/modeldb/Sato_2021_y.R"
        push_task_branch(repo, "claude/c", {model: "# the branch's copy\n"}, "Add Ito 2020")
        push_task_branch(repo, "claude/s", {same: "# main's copy\n"}, "Add Sato 2021")
        update_main(repo, {model: "# main's copy\n", same: "# main's copy\n"}, "Ship both")

        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert proc.returncode == 4, proc.stdout
        assert proc.stderr == (
            f"ERROR: origin/claude/c adds {model}, which origin/main already has with other"
            " content.\n"
            "    -X theirs would keep only the last one merged. Reletter one branch's files or"
            " --exclude-ref one of them, then re-run.\n"
        )
        proc = run(
            "bash", MERGE_BRANCHES, "--repo", repo, "--dry-run", "--exclude-ref", "origin/claude/c"
        )
        assert (proc.returncode, proc.stderr) == (0, "")

    @pytest.mark.parametrize("against", ["branch", "base"])
    def test_a_rename_onto_a_path_counts_as_adding_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, against: str
    ) -> None:
        """claude/r renames Old.R onto Ito_2020_x.R, with an edit. With rename
        detection the survey saw a rename, not an added path, and -X theirs
        replaced claude/a's model, or main's, without a word."""
        old = "inst/modeldb/Old_2010_o.R"
        model = "inst/modeldb/Ito_2020_x.R"
        body = "".join(f"line {k}\n" for k in range(40))
        repo = new_repo(tmp_path, monkeypatch, {old: body})
        git(repo, "checkout", "-q", "-b", "claude/r", "main")
        git(repo, "mv", old, model)
        (repo / model).write_text(body + "renamed\n")
        git(repo, "commit", "-qam", "Rename Old onto Ito 2020")
        git(repo, "push", "-q", "origin", "claude/r")
        git(repo, "checkout", "-q", "main")
        if against == "branch":
            push_task_branch(repo, "claude/a", {model: "# Ito 2020\n"}, "Add Ito 2020")
            message = (
                "ERROR: the same new path is added with different content by more than one"
                f" branch:\n    {model}  <-  origin/claude/a origin/claude/r\n"
            )
        else:
            update_main(repo, {model: "# Ito 2020\n"}, "Ship Ito 2020")
            message = (
                f"ERROR: origin/claude/r adds {model}, which origin/main already has with other"
                " content.\n"
            )
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert (proc.returncode, proc.stderr) == (
            4,
            message + "    -X theirs would keep only the last one merged. Reletter one branch's"
            " files or --exclude-ref one of them, then re-run.\n",
        )

    def test_unresolvable_base_is_a_preflight_error(self, repo: Path) -> None:
        """It used to make every branch 0 ahead and report nothing to do."""
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--base", "origin/nope", "--dry-run")
        assert (proc.returncode, proc.stderr) == (
            3,
            "ERROR: --base 'origin/nope' does not resolve to a commit\n",
        )

    def test_a_branch_without_a_merge_base_stops_the_survey(self, repo: Path) -> None:
        """Its collision check used to fail silently, so it was never checked."""
        git(repo, "checkout", "-q", "--orphan", "claude/orphan")
        git(repo, "rm", "-rq", "--cached", ".")
        commit(repo, {"inst/modeldb/A_2020_a.R": "# another paper\n"}, "Add A 2020 again")
        git(repo, "push", "-q", "origin", "claude/orphan")
        git(repo, "checkout", "-q", "-f", "main")
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert proc.returncode == 3, proc.stdout
        assert proc.stderr.endswith(
            "ERROR: cannot diff origin/claude/orphan against its merge base with origin/main"
            " (no merge base, or a shallow clone?)\n"
        )

    def test_excluding_every_branch_is_an_error(self, repo: Path) -> None:
        """It used to leave one empty entry, surveyed as the branch ""."""
        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--dry-run",
            "--exclude-ref",
            "origin/claude/a",
            "--exclude-ref",
            "origin/claude/b",
            "--exclude-ref",
            "origin/claude/merged",
        )
        assert (proc.returncode, proc.stderr) == (
            3,
            "ERROR: no branches matched refspec 'origin/claude/*' under refs/remotes/"
            " (after any --exclude-ref) and no --extra-ref supplied\n",
        )

    def test_without_a_terminal_it_stops_at_the_prompt(self, repo: Path) -> None:
        """An agent's shell: read got EOF and the run ended with exit 1, silently."""
        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--skip-r-regen",
            "--skip-check",
            "--skip-vignettes",
            "--skip-push",
        )
        assert (proc.returncode, proc.stderr) == (
            3,
            "ERROR: stdin is not a terminal, so nobody can confirm merging 2 branches."
            " Re-run with --yes to proceed without the prompt.\n",
        )
        assert not (repo / ".worktrees").exists()

    @pytest.mark.parametrize(
        ("missing", "message"),
        [
            (
                "Rscript",
                "ERROR: Rscript is not on PATH. Install R, or pass --skip-r-regen,"
                " --skip-check and --skip-vignettes and run those steps elsewhere.\n",
            ),
            (
                "python3",
                "ERROR: python3 is not on PATH; the union-merge, dedup, restore and verify"
                " steps need it.\n",
            ),
        ],
    )
    def test_a_missing_tool_stops_it_before_anything_is_created(
        self, missing: str, message: str, repo: Path, tmp_path: Path
    ) -> None:
        """Rscript used to be looked for only after the merges."""
        proc = run(
            "bash", MERGE_BRANCHES, "--repo", repo, "--yes", env=_env_without(tmp_path, missing)
        )
        assert (proc.returncode, proc.stderr) == (3, message), proc.stdout
        assert not (repo / ".worktrees").exists()

    def _full_run(
        self, repo: Path, env: dict[str, str], *extra: str
    ) -> subprocess.CompletedProcess[str]:
        """Everything but the R regeneration, devtools::check and the push."""
        return run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--yes",
            "--skip-r-regen",
            "--skip-check",
            "--skip-push",
            "--branch-name",
            CONSOLIDATION,
            *extra,
            env=env,
        )

    def test_full_run_repairs_the_merge_and_passes_the_gates(
        self, repo: Path, tmp_path: Path
    ) -> None:
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": PASSING_VALIDATOR}))
        proc = self._full_run(repo, env)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (repo / ".worktrees" / CONSOLIDATION / REGISTER).read_text() == REPAIRED
        assert VERIFIER_OK in proc.stdout
        assert "SUMMARY: 1 ok / 0 failed / 1 total\n    all vignettes rendered cleanly\n" in (
            proc.stdout
        )
        assert "\nMerge 2 claude/* branches (2 new models)\n" in proc.stdout

    @pytest.mark.parametrize(
        ("fails", "at"),
        [
            ("*dedup-base-copy.md*", 'base_copy="$(git rev-parse'),
            ('"log -1 --format=%s "*', "subj=$(git log -1"),
        ],
        ids=["in-a-function", "in-a-command-substitution"],
    )
    def test_an_unexpected_failure_exits_1_and_says_where_once(
        self, repo: Path, tmp_path: Path, fails: str, at: str
    ) -> None:
        """A git command that fails inside a function (run_dedup) exits 1 with
        the unexpected-failure message, as the header documents, and the
        message gives git's status. One that fails in a command substitution
        is reported once, by the shell that ran it, with git's status."""
        real = shutil.which("git")
        assert real is not None
        fake = (
            f'#!/bin/bash\ncase "$*" in {fails}) exit 128 ;; esac\nexec {shlex.quote(real)} "$@"\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"git": fake}))
        proc = self._full_run(repo, env, "--skip-vignettes")
        lines = MERGE_BRANCHES.read_text().splitlines()
        line = next(number for number, text in enumerate(lines, 1) if at in text)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert proc.stderr.count("unexpected failure") == 1, proc.stderr
        assert f"ERROR: unexpected failure (exit 128) at line {line}\n" in proc.stderr

    def test_the_validators_rxode2_lines_reach_the_console(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """The console shows only some of the validator's lines; a warning
        that the workers' rxode2 is not CI's must be one of them."""
        rxode2 = (
            "--- rxode2 the workers load: 5.1.8.9000, RemoteSha aaa (/lib/rxode2) ---\n"
            "--- rxode2 CI installs (https://x): 5.1.8.9000, RemoteSha bbb, built today ---\n"
            "WARNING: rxode2 here (RemoteSha aaa) is not the r-universe build CI renders with\n"
        )
        validator = PASSING_VALIDATOR.replace(
            'echo "SUMMARY',
            f"printf '%s' {shlex.quote(rxode2)}\necho '[OK 1.0s] x.Rmd'\necho \"SUMMARY",
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": validator}))
        proc = self._full_run(repo, env)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (
            rxode2 + "SUMMARY: 1 ok / 0 failed / 1 total\n    all vignettes rendered cleanly\n"
        ) in proc.stdout

    def test_a_validator_that_dies_before_any_result_fails_the_gate(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """It used to find no "ok":false, report every vignette clean, and push."""
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": DYING_VALIDATOR}))
        proc = self._full_run(repo, env)
        assert proc.returncode == 8, proc.stdout
        assert "all vignettes rendered cleanly" not in proc.stdout
        assert (
            "ERROR: the vignette validator exited 2 without recording a result. Its last lines:\n"
            "    there is no package called callr\n"
        ) in proc.stderr

    def test_a_verifier_that_cannot_run_stops_the_run(self, repo: Path, tmp_path: Path) -> None:
        """Exit 1 is a verdict to reconcile by hand; exit 2 is no verdict at all."""
        crashing_python = (
            f'#!/bin/bash\ncase "$1" in */verify_section_headers.py) exit 3 ;; esac\n'
            f'exec {sys.executable} "$@"\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"python3": crashing_python}))
        proc = self._full_run(repo, env, "--skip-vignettes")
        assert proc.returncode == 5, proc.stdout
        assert proc.stderr.endswith(
            "ERROR: (verifier) verify_section_headers.py could not run (exit 3)\n"
            f"ERROR: verify_branch_contributions.sh could not run on {REGISTER} (exit 2).\n"
        )

    def test_a_dedup_check_that_crashes_could_not_run(self, repo: Path, tmp_path: Path) -> None:
        """Exit 2 from the dedup's --check is a crash, not "duplicates remain"."""
        crash = (
            '#!/bin/bash\ncase "$*" in *dedup_canonical_headers.py*--check*) exit 2 ;; esac\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"python3": crash}))
        proc = self._full_run(repo, env, "--skip-vignettes")
        assert proc.returncode == 5, proc.stdout + proc.stderr
        assert proc.stderr.endswith(
            f"ERROR: dedup_canonical_headers.py could not run on {REGISTER} (exit 2).\n"
        )

    @staticmethod
    def _lose_lkst(repo: Path, registers: tuple[str, ...] = (REGISTER,)) -> None:
        """claude/a2 and claude/b2 register LKST under a ``##`` section of their
        own in each of ``registers``. -X theirs keeps claude/b2's section, and
        the union keeps sections apart, so it cannot fold claude/a2's model
        back in: which section is right is a judgement."""
        for name, model in (("a2", "A2_2020_x.R"), ("b2", "B2_2021_y.R")):
            block = (
                f"\n## Section from {name}\n\n### LKST (**canonical for lkst**)\n\n"
                f"- **Example models:** `{model}` ({name}).\n"
            )
            files = {register: BASE_REGISTER + block for register in registers}
            push_task_branch(repo, f"claude/{name}", files, f"Register LKST ({name})")

    @staticmethod
    def _loss_stop(repo: Path, files: str | None, lines: bool = True) -> str:
        """The STOP for losses the verifier reports from ``files`` (None: none)
        and, with ``lines``, the line check."""
        wt = repo / ".worktrees" / CONSOLIDATION
        report = git(
            wt, "rev-parse", "--path-format=absolute", "--git-path", "hand-union-report.md"
        )
        finish = (
            f"bash {shlex.quote(str(MERGE_BRANCHES))} --repo {shlex.quote(str(repo))}"
            f" --branch-name {CONSOLIDATION} --finish"
        )
        kinds = accept = ""
        if files is not None:
            kinds += (
                f"  - the verifier: a model, header or source alias missing from\n    {files}\n"
            )
            accept += " --accept-verifier-losses"
        if lines:
            kinds += "  - the line check: lines missing from the result\n"
            accept += " --accept-line-losses"
        return (
            "\n"
            "STOP: every step but the push ran, but something a merged branch added is\n"
            "  missing, and no repair put it back. Reported by\n"
            f"{kinds}"
            "  Each is in the hand-union report, with any wording a repair set aside:\n"
            f"    {report.strip()}\n"
            "  (it goes with the worktree, git worktree remove, so copy it to keep it).\n"
            f"  1. In the worktree {wt}, reconcile each by hand, union any wording\n"
            "     set aside into the register, keeping each source's attribution, and\n"
            "     commit.\n"
            "  2. Then push the branch and print the PR text. --finish runs the checks\n"
            "     again first, and stops while a loss is left unless you add\n"
            f"    {accept}:\n"
            f"     {finish} --hand-union-done\n"
        )

    @pytest.mark.parametrize("accept", [False, True], ids=["stops", "accepted"])
    def test_a_loss_the_repairs_cannot_fix_stops_before_the_push_unless_accepted(
        self, repo: Path, tmp_path: Path, accept: bool
    ) -> None:
        """The loss goes to the hand-union report, from the verifier and from
        the line check, and every later step runs; the run stops before the
        push, with the worktree and its branch kept. With
        --accept-verifier-losses and --accept-line-losses each is a warning and
        the run finishes."""
        self._lose_lkst(repo)
        proc = self._full_run(
            repo,
            _env_with_first(_bin_dir(tmp_path, "bin", {})),
            "--skip-vignettes",
            "--exclude-ref",
            "origin/claude/a",
            "--exclude-ref",
            "origin/claude/b",
            *(["--accept-verifier-losses", "--accept-line-losses"] if accept else []),
        )
        wt = repo / ".worktrees" / CONSOLIDATION
        report = Path(
            git(
                wt, "rev-parse", "--path-format=absolute", "--git-path", "hand-union-report.md"
            ).strip()
        )
        assert "    LKST  <-  A2_2020_x.R   (from claude/a2)\n" in proc.stdout
        assert "==> Checking the registers for base content the merge reverted\n" in proc.stdout
        lines_lost = (
            f"ERROR: (lines) 2 line(s) a merged branch added are missing from {REGISTER}:\n"
            "    [claude/a2] ## Section from a2\n"
            "    [claude/a2] Example models of Section from a2 / LKST: `A2_2020_x.R` (a2)\n"
        )
        assert lines_lost in proc.stdout
        warning = f"WARNING: verifier reported missing contributions in {REGISTER}.\n"
        line_warning = "WARNING: the line check reported lines a merged branch added missing from the result.\n"
        if accept:
            assert proc.returncode == 0, proc.stdout + proc.stderr
            assert warning in proc.stdout
            assert line_warning in proc.stdout
            assert not report.exists() or "missing" not in report.read_text()
            return
        assert proc.returncode == 9, proc.stdout + proc.stderr
        assert warning not in proc.stdout
        assert line_warning not in proc.stdout
        assert (
            f"    (verifier) the contributions missing from {REGISTER} are in the hand-union"
            " report; the run stops before the push.\n"
        ) in proc.stdout
        assert proc.stderr.endswith(self._loss_stop(repo, REGISTER))
        assert "NOTE: a hand union is still pending" not in proc.stderr
        text = report.read_text()
        assert text.startswith(
            f"# Contributions missing from {REGISTER}\n"
            "\n"
            "The contribution verifier reports each model, header or source alias below,\n"
            f"which a merged branch added, missing from {REGISTER}; no repair put it back.\n"
            "Reconcile each by hand and commit; --accept-verifier-losses accepts any you\n"
            "leave.\n"
            "\n"
            "````\n"
        )
        assert "    LKST  <-  A2_2020_x.R   (from claude/a2)\n" in text
        assert (
            "# Lines missing from the merge result\n"
            "\n"
            "The line check reports each line below, which a merged branch added, missing\n"
            "from the merge result: a later merge's -X theirs hunk overwrote it, or a repair\n"
            "reworded it. Put each back, or union it into the line that replaced it, and\n"
            "commit; --accept-line-losses accepts any you leave.\n"
            "\n"
            "````\n"
        ) in text
        assert lines_lost in text
        assert wt.is_dir()
        assert git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{CONSOLIDATION}")

    def _stop_on_lost_lkst(self, repo: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """A run that loses claude/a2's LKST model, and the --finish it prints."""
        self._lose_lkst(repo)
        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--yes",
            "--skip-r-regen",
            "--skip-check",
            "--skip-vignettes",
            "--branch-name",
            CONSOLIDATION,
            "--exclude-ref",
            "origin/claude/a",
            "--exclude-ref",
            "origin/claude/b",
        )
        assert proc.returncode == 9, proc.stdout + proc.stderr
        finish = shlex.split(proc.stderr.rstrip("\n").splitlines()[-1])
        assert finish[-2:] == ["--finish", "--hand-union-done"]
        return proc, finish

    def test_finish_pushes_past_a_loss_left_only_when_accepted(self, repo: Path) -> None:
        """--finish re-runs the verifier and the line check: while either
        still reports the loss, --finish stops, without --hand-union-done and
        with it, and prints the command with the flags that accept what is
        left; accepting only the verifier's losses still stops it."""
        proc, finish = self._stop_on_lost_lkst(repo)
        unconfirmed = run(*finish[:-1])
        assert unconfirmed.returncode == 9, unconfirmed.stdout + unconfirmed.stderr
        assert shlex.split(unconfirmed.stderr.rstrip("\n").splitlines()[-1]) == finish
        left = run(*finish)
        assert left.returncode == 9, left.stdout + left.stderr
        assert "    LKST  <-  A2_2020_x.R   (from claude/a2)\n" in left.stdout
        printed = proc.stderr.rstrip("\n").splitlines()[-1].strip()
        assert left.stderr.endswith(
            "\nSTOP: something a merged branch added is still missing (listed above).\n"
            "  Reported by\n"
            "  - the verifier: a model, header or source alias missing from\n"
            f"    {REGISTER}\n"
            "  - the line check: lines missing from the result\n"
            f"  Reconcile each by hand in {repo / '.worktrees' / CONSOLIDATION} and commit,"
            " then run --finish again; to\n"
            "  push with what is left, accept it:\n"
            f"     {printed} --accept-verifier-losses --accept-line-losses\n"
        )
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) == ""
        verifier_only = run(*finish, "--accept-verifier-losses")
        assert verifier_only.returncode == 9, verifier_only.stdout + verifier_only.stderr
        assert verifier_only.stderr.endswith(
            "  - the line check: lines missing from the result\n"
            f"  Reconcile each by hand in {repo / '.worktrees' / CONSOLIDATION} and commit,"
            " then run --finish again; to\n"
            "  push with what is left, accept it:\n"
            f"     {printed} --accept-verifier-losses --accept-line-losses\n"
        )
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) == ""
        done = run(*finish, "--accept-verifier-losses", "--accept-line-losses")
        assert done.returncode == 0, done.stdout + done.stderr
        assert f"WARNING: verifier reported missing contributions in {REGISTER}.\n" in done.stdout
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) != ""

    def test_finish_gates_the_commits_the_run_merged_not_the_refs_now(self, repo: Path) -> None:
        """claude/a2, whose model the merge lost, is force-pushed to unrelated
        content after the stop. --finish checks the commit the run merged, so
        the loss still stops it, and the rewritten ref changes nothing."""
        _, finish = self._stop_on_lost_lkst(repo)
        merged = git(repo, "rev-parse", "origin/claude/a2").strip()
        git(repo, "checkout", "-q", "-B", "rewrite", "main")
        commit(repo, {"inst/other.txt": "unrelated\n"}, "Rewrite claude/a2")
        git(repo, "push", "-q", "--force", "origin", "rewrite:claude/a2")
        git(repo, "checkout", "-q", "main")
        git(repo, "fetch", "-q", "origin")
        assert git(repo, "rev-parse", "origin/claude/a2").strip() != merged
        left = run(*finish)
        assert left.returncode == 9, left.stdout + left.stderr
        assert "    LKST  <-  A2_2020_x.R   (from claude/a2)\n" in left.stdout
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) == ""

    def test_finish_needs_no_flag_once_every_loss_is_reconciled(self, repo: Path) -> None:
        """Filed by hand, claude/a2's model and section satisfy the verifier
        --finish re-runs, so --accept-verifier-losses is not needed."""
        _, finish = self._stop_on_lost_lkst(repo)
        wt = repo / ".worktrees" / CONSOLIDATION
        text = (wt / REGISTER).read_text()
        reconciled = text.replace("`B2_2021_y.R` (b2).", "`B2_2021_y.R` (b2), `A2_2020_x.R` (a2).")
        (wt / REGISTER).write_text(reconciled + "\n## Section from a2\n")
        git(wt, "commit", "-qam", "File A2 under LKST by hand")
        done = run(*finish)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "WARNING" not in done.stdout
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) != ""

    def test_finish_stops_on_a_hand_edit_that_reverts_base_content(self, repo: Path) -> None:
        """A hand edit committed after the stop that drops the base's WT block
        is caught by the revert check --finish re-runs, and nothing is pushed."""
        proc, finish = self._stop_on_lost_lkst(repo)
        wt = repo / ".worktrees" / CONSOLIDATION
        wt_block = "### WT (**canonical for body weight**)\n\n- **Example models:** `Base_2000_x.R` (base model).\n"
        (wt / REGISTER).write_text((wt / REGISTER).read_text().replace(wt_block, ""))
        git(wt, "commit", "-qam", "A hand edit that drops WT")
        done = run(*finish, "--accept-verifier-losses")
        assert done.returncode == 5, done.stdout + done.stderr
        assert "ERROR: (reverts)" in done.stdout
        printed = proc.stderr.rstrip("\n").splitlines()[-1].strip()
        assert done.stderr.endswith(
            "ERROR: the merge reverted register content origin/main has (listed above). Nothing\n"
            f"  was repaired: restore it by hand in {wt} and commit, then run\n"
            f"     {printed.removesuffix(' --hand-union-done')}\n"
        )
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) == ""

    @staticmethod
    def _stop_with_extra_refs(
        repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """feature/a2 and feature/b2, outside the pattern, each register LKST
        under a section of their own and are merged with --extra-ref; a2's
        model is lost. The run stops (exit 9), and the --finish it prints."""
        for name, model in (("a2", "A2_2020_x.R"), ("b2", "B2_2021_y.R")):
            block = (
                f"\n## Section from {name}\n\n### LKST (**canonical for lkst**)\n\n"
                f"- **Example models:** `{model}` ({name}).\n"
            )
            push_task_branch(
                repo, f"feature/{name}", {REGISTER: BASE_REGISTER + block}, f"LKST ({name})"
            )
        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--yes",
            "--skip-r-regen",
            "--skip-check",
            "--skip-vignettes",
            "--branch-name",
            CONSOLIDATION,
            "--exclude-ref",
            "origin/claude/a",
            "--exclude-ref",
            "origin/claude/b",
            "--extra-ref",
            "origin/feature/a2",
            "--extra-ref",
            "origin/feature/b2",
        )
        assert proc.returncode == 9, proc.stdout + proc.stderr
        return proc, shlex.split(proc.stderr.rstrip("\n").splitlines()[-1])

    def test_finish_verifies_with_the_runs_extra_refs(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The printed --finish names no --extra-ref, and still checks the
        branches the run merged with them: the loss stops it."""
        _, finish = self._stop_with_extra_refs(repo, monkeypatch, tmp_path)
        assert "--extra-ref" not in finish
        done = run(*finish)
        assert done.returncode == 9, done.stdout + done.stderr
        assert "    LKST  <-  A2_2020_x.R   (from feature/a2)\n" in done.stdout
        assert git(repo, "ls-remote", "origin", CONSOLIDATION) == ""

    @pytest.mark.parametrize(
        ("given", "message"),
        [
            (
                ["--base", "origin/claude/a"],
                "--finish uses the run's --base 'origin/main'; --base 'origin/claude/a'"
                " conflicts with it.",
            ),
            (
                ["--extra-ref", "origin/feature/a2"],
                "--finish uses the run's --extra-ref values (origin/feature/a2,"
                " origin/feature/b2); those given conflict with them.",
            ),
            (
                ["--pattern", "origin/feature/*"],
                "--finish uses the run's --pattern 'origin/claude/*'; --pattern"
                " 'origin/feature/*' conflicts with it.",
            ),
        ],
        ids=["base", "extra-ref", "pattern"],
    )
    def test_finish_refuses_an_input_that_conflicts_with_the_runs(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        given: list[str],
        message: str,
    ) -> None:
        _, finish = self._stop_with_extra_refs(repo, monkeypatch, tmp_path)
        refused = run(*finish, *given)
        assert (refused.returncode, refused.stderr) == (2, f"ERROR: {message}\n")

    def test_finish_checks_a_pruned_ref_at_the_commit_the_run_merged(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """feature/a2, whose model the merge lost, is pruned after the stop; its
        merged commit is still in the objects, so --finish checks that commit
        and the loss still stops it."""
        _, finish = self._stop_with_extra_refs(repo, monkeypatch, tmp_path)
        git(repo, "update-ref", "-d", "refs/remotes/origin/feature/a2")
        left = run(*finish)
        assert left.returncode == 9, left.stdout + left.stderr
        assert "    LKST  <-  A2_2020_x.R   (from feature/a2)\n" in left.stdout

    def test_finish_stops_when_a_recorded_commit_is_missing(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A merged commit the record names that the objects lack cannot be
        checked, so --finish names it and stops."""
        _, finish = self._stop_with_extra_refs(repo, monkeypatch, tmp_path)
        wt = repo / ".worktrees" / CONSOLIDATION
        inputs = Path(
            git(wt, "rev-parse", "--path-format=absolute", "--git-path", "merge-inputs").strip()
        )
        merged = git(repo, "rev-parse", "origin/feature/a2").strip()
        missing = "0" * 40
        inputs.write_text(inputs.read_text().replace(merged, missing))
        refused = run(*finish)
        assert (refused.returncode, refused.stderr) == (
            3,
            f"ERROR: --finish: the run merged origin/feature/a2 at {missing}, which is not in"
            " this repository's objects; fetch it, then run --finish again.\n",
        )

    @pytest.mark.parametrize(
        ("comp", "flags"),
        [
            ("inst/references/compartment-names.md", ()),
            (
                "refs/comp,names.md",
                ("--no-register-files", "--register-file", "refs/comp,names.md"),
            ),
        ],
        ids=["default-register", "comma-in-path"],
    )
    def test_every_register_is_checked_before_the_stop(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        comp: str,
        flags: tuple[str, ...],
    ) -> None:
        """Every register's losses are recorded before the stop, which names
        each register's path as it is, a comma in it included."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER, comp: BASE_REGISTER})
        self._lose_lkst(repo, (REGISTER, comp))
        proc = self._full_run(
            repo, _env_with_first(_bin_dir(tmp_path, "bin", {})), "--skip-vignettes", *flags
        )
        assert proc.returncode == 9, proc.stdout + proc.stderr
        assert proc.stderr.endswith(self._loss_stop(repo, f"{REGISTER}, {comp}"))
        wt = repo / ".worktrees" / CONSOLIDATION
        report = git(
            wt, "rev-parse", "--path-format=absolute", "--git-path", "hand-union-report.md"
        )
        text = Path(report.strip()).read_text()
        assert f"# Contributions missing from {REGISTER}\n" in text
        assert f"# Contributions missing from {comp}\n" in text

    def test_a_heading_name_lost_and_a_verifier_loss_give_one_set_of_instructions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """main has ``### fm_a``; claude/adds heads it ``fm_a, fm_b`` and files
        a model, claude/keeps rewords it and merges last. The restore reports
        the lost name and the verifier the lost placement; both are in one
        report, and one STOP says what to do."""
        fm_a = "\n### fm_a (**canonical for fm_a**)\n\n- **Example models:** `X_2020_x.R` (x).\n"
        base = BASE_REGISTER + fm_a
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: base})
        adds = base.replace(
            "fm_a (**canonical for fm_a**)", "fm_a, fm_b (**canonical for fm_a, fm_b**)"
        )
        adds = adds.replace("`X_2020_x.R` (x).", "`X_2020_x.R` (x), `Y_2021_y.R` (y).")
        push_task_branch(
            repo, "claude/adds", {REGISTER: adds, "inst/modeldb/Y_2021_y.R": "# Y\n"}, "Add Y"
        )
        keeps = base.replace("canonical for fm_a**", "canonical for fm_a, reworded**")
        push_task_branch(
            repo, "claude/keeps", {REGISTER: keeps, "inst/modeldb/K_2021_k.R": "# K\n"}, "Add K"
        )
        proc = self._full_run(
            repo, _env_with_first(_bin_dir(tmp_path, "bin", {})), "--skip-vignettes"
        )
        assert proc.returncode == 9, proc.stdout + proc.stderr
        # The restore set the heading's lost name aside in the report, so the
        # line check leaves that line to the hand union.
        assert proc.stderr.endswith(self._loss_stop(repo, REGISTER, lines=False))
        assert (
            f"    (lines) 1 more from {REGISTER} a repair set aside in the hand-union report,"
            " for the hand union\n"
        ) in proc.stdout
        assert "ERROR:" not in proc.stderr
        assert "NOTE: a hand union is still pending" not in proc.stderr
        wt = repo / ".worktrees" / CONSOLIDATION
        report = git(
            wt, "rev-parse", "--path-format=absolute", "--git-path", "hand-union-report.md"
        )
        text = Path(report.strip()).read_text()
        assert "### heading name fm_b, which claude/adds added\n" in text
        assert f"# Contributions missing from {REGISTER}\n" in text

    def test_a_branch_left_out_leaves_no_trace_in_the_register(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Every repair and verify step used to read it anyway.

        On 2026-09-29 the 18 branches left out with --exclude-ref put 8 orphan
        Example-models entries into covariate-columns.md, and the verifiers
        reported their contributions missing.
        """
        _branch_left_out(repo)
        proc = self._full_run(
            repo,
            _env_with_first(_bin_dir(tmp_path, "bin", {})),
            "--skip-vignettes",
            "--exclude-ref",
            "origin/claude/c",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (repo / ".worktrees" / CONSOLIDATION / REGISTER).read_text() == REPAIRED
        assert VERIFIER_OK in proc.stdout
        assert (
            f"    (reverts) OK — nothing origin/main has in {REGISTER} was reverted by the merge\n"
        ) in proc.stdout

    def test_every_register_gets_the_union_and_keeps_its_sections_apart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """compartment-names.md registers ``central`` as a compartment and as
        a suffix, in two ``##`` sections. claude/a and claude/b each add a
        model to the compartment's field, and -X theirs keeps claude/b's;
        claude/c adds one to the suffix's. The union puts claude/a's back in
        the compartment's field only, and the per-section dedup finds no
        duplicate."""
        comp = "inst/references/compartment-names.md"
        base = (
            "# Compartment names\n\n## Compartments\n\n### central (**the central compartment**)\n\n"
            "- **Example models:** `Base_2000_x.R` (base).\n\n## Metabolite suffixes\n\n"
            "### central (**a metabolite suffix**)\n\n"
            "- **Example models:** `Base_2000_y.R` (suffix base).\n"
        )
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER, comp: base})
        for name, field, entry in (
            ("a", "(base).", "`A_2020_a.R` (a)"),
            ("b", "(base).", "`B_2021_b.R` (b)"),
            ("c", "(suffix base).", "`C_2022_c.R` (c)"),
        ):
            text = base.replace(field, f"{field[:-1]}, {entry}.")
            push_task_branch(repo, f"claude/{name}", {comp: text}, f"Add {name}")
        proc = self._full_run(
            repo, _env_with_first(_bin_dir(tmp_path, "bin", {})), "--skip-vignettes"
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        wt = repo / ".worktrees" / CONSOLIDATION
        assert (wt / comp).read_text() == base.replace(
            "(base).", "(base), `B_2021_b.R` (b), `A_2020_a.R` (a)."
        ).replace("(suffix base).", "(suffix base), `C_2022_c.R` (c).")
        assert git(wt, "log", "--format=%s", "origin/main..HEAD", "--", comp).splitlines()[0] == (
            f"Reconstruct {comp}: union of all branches' contributions"
        )
        assert f"==> Union-merging {comp}\n" in proc.stdout
        assert (
            f"    (lines) OK — every line a merged branch added to {comp} is in the merge result\n"
        ) in proc.stdout
        check = run_helper("dedup_canonical_headers.py", "--check", wt / comp)
        assert check.returncode == 0, check.stdout + check.stderr

    def test_register_content_the_merge_reverted_stops_the_run(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Main rewords the WT line and adds a note under it after both branches forked.

        Both branches rewrote that line, so -X theirs keeps their older copy,
        without the note. The union merger puts main's longer annotation back,
        since it rebuilds Example-models lines, but nothing restores the note:
        the run stops before the R steps, and repairs nothing.
        """
        reworded = "(base model, reworded on main).\n- **Notes:** Added on main."
        update_main(repo, {REGISTER: BASE_REGISTER.replace("(base model).", reworded)}, "note")
        proc = self._full_run(
            repo, _env_with_first(_bin_dir(tmp_path, "bin", {})), "--skip-vignettes"
        )
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 5, proc.stdout
        assert (
            f"\nERROR: (reverts) 1 block(s) of {REGISTER} lost content that origin/main has:\n"
            "    ## Body size\n"
            "    ### WT (**canonical for body weight**)\n"
            "      missing line: - **Notes:** Added on main.\n"
        ) in proc.stdout
        assert proc.stderr.endswith(
            "ERROR: the merge reverted register content origin/main has (listed above). Nothing\n"
            f"  was repaired: restore it by hand in {wt} and commit, then run\n"
            f"     bash {shlex.quote(str(MERGE_BRANCHES))} --repo {shlex.quote(str(repo))}"
            f" --branch-name {CONSOLIDATION} --finish\n"
        )
        assert "==> Regenerating" not in proc.stdout
        assert (wt / REGISTER).read_text() == (
            BASE_REGISTER.replace(
                "(base model).",
                "(base model, reworded on main), `B_2021_b.R` (b note), `A_2020_a.R` (a note).",
            )
            + BMI_BLOCK
            + HT_BLOCK
        )


def _not_included(*rows: str) -> str:
    """The PR text's section for the WIP and held branches the survey left out."""
    listed = "".join(f"- {row}\n" for row in rows)
    return (
        "\n### Not included\n\n"
        "Left out because the tip commit marks the branch WIP or held\n"
        "(`--include-wip-ref <ref>` merges one anyway):\n\n"
        f"{listed}\n### Mechanical regeneration commit\n"
    )


# claude/w's model, in TestWipBranches.
WIP_MODEL = {"inst/modeldb/W_2016_w.R": "# W\n"}


class TestWipBranches:
    """The survey leaves out a branch whose tip commit subject marks it WIP
    or held: on top of claude/a and claude/b, claude/w carries a model."""

    @staticmethod
    def _merge(repo: Path, env: dict[str, str], *flags: str) -> subprocess.CompletedProcess[str]:
        return run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            *flags,
            env=env,
        )

    def _full(self, repo: Path, tmp_path: Path, *flags: str) -> subprocess.CompletedProcess[str]:
        """Every step but the regeneration, check and the push."""
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": PASSING_VALIDATOR}))
        return self._merge(
            repo, env, "--yes", "--skip-r-regen", "--skip-check", "--skip-push", *flags
        )

    @staticmethod
    def _merged(repo: Path, ref: str) -> bool:
        wt = repo / ".worktrees" / CONSOLIDATION
        proc = run("git", "-C", wt, "merge-base", "--is-ancestor", ref, "HEAD")
        assert proc.returncode in (0, 1), proc.stderr
        return proc.returncode == 0

    def test_a_wip_tip_is_left_out_and_listed(self, repo: Path, tmp_path: Path) -> None:
        """--dry-run names it with its subject; the run merges the others,
        records it for --finish and lists it under "Not included"."""
        push_task_branch(repo, "claude/w", WIP_MODEL, "WIP: x")
        excluded = "    excluding origin/claude/w, whose tip is WIP or held: WIP: x\n"
        dry = self._merge(repo, os.environ.copy(), "--dry-run")
        assert (dry.returncode, dry.stderr) == (0, ""), dry.stdout
        assert excluded + "    found 2 unmerged branch(es):\n" in dry.stdout
        assert [row[0] for row in _survey_rows(dry.stdout)] == ["claude/a", "claude/b"]
        proc = self._full(repo, tmp_path)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert excluded in proc.stdout
        assert (self._merged(repo, "origin/claude/a"), self._merged(repo, "origin/claude/w")) == (
            True,
            False,
        )
        assert _not_included("`claude/w`: WIP: x") in proc.stdout
        wt = repo / ".worktrees" / CONSOLIDATION
        inputs = git(wt, "rev-parse", "--path-format=absolute", "--git-path", "merge-inputs")
        assert "\nwip-excluded\torigin/claude/w\tWIP: x\n" in Path(inputs.strip()).read_text()

    def test_only_the_tip_counts(self, repo: Path, tmp_path: Path) -> None:
        """A WIP commit a later commit finished is merged like any other."""
        push_task_branch(repo, "claude/w", WIP_MODEL, "WIP: x")
        push_more(repo, "claude/w", {"inst/modeldb/W_2016_w.R": "# W, done\n"}, "Add W 2016 model")
        proc = self._full(repo, tmp_path)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "whose tip is WIP or held" not in proc.stdout
        assert [row[0] for row in _survey_rows(proc.stdout)] == [
            "claude/a",
            "claude/b",
            "claude/w",
        ]
        assert self._merged(repo, "origin/claude/w")
        assert "### Not included" not in proc.stdout

    def test_a_merge_on_top_of_a_wip_commit_leaves_it_held(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Main merged into a parked branch does not finish its work."""
        push_task_branch(repo, "claude/w", WIP_MODEL, "WIP: x")
        git(repo, "checkout", "-q", "-B", "claude/w", "origin/claude/w")
        git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
        git(repo, "commit", "-q", "--allow-empty", "-m", "Finish something else")
        git(repo, "checkout", "-q", "claude/w")
        git(repo, "merge", "-q", "--no-ff", "-m", "Merge main into claude/w", "side")
        git(repo, "push", "-q", "origin", "claude/w")
        git(repo, "checkout", "-q", "main")
        proc = self._full(repo, tmp_path)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "    excluding origin/claude/w, whose tip is WIP or held: WIP: x\n" in proc.stdout
        assert not self._merged(repo, "origin/claude/w")
        assert _not_included("`claude/w`: WIP: x") in proc.stdout

    def test_include_wip_ref_merges_it(self, repo: Path, tmp_path: Path) -> None:
        """A named WIP branch is merged and said to be; a name that matches
        no WIP or held branch is a warning."""
        push_task_branch(repo, "claude/w", WIP_MODEL, "WIP: x")
        proc = self._full(
            repo,
            tmp_path,
            "--include-wip-ref",
            "origin/claude/w",
            "--include-wip-ref",
            "origin/claude/a",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (
            "    including origin/claude/w, whose tip is WIP or held (--include-wip-ref): WIP: x\n"
            "    found 3 unmerged branch(es):\n"
        ) in proc.stdout
        assert proc.stderr.startswith(
            "WARNING: --include-wip-ref 'origin/claude/a' matched no unmerged branch whose tip"
            " is WIP or held\n"
        )
        assert self._merged(repo, "origin/claude/w")
        assert "### Not included" not in proc.stdout

    def test_every_candidate_wip_or_held_exits_3(self, repo: Path) -> None:
        """As when --exclude-ref leaves nothing: nothing is created."""
        push_task_branch(repo, "claude/w", WIP_MODEL, "WIP: x")
        push_task_branch(
            repo, "claude/h", {"inst/modeldb/H_2016_h.R": "# H\n"}, "H held for review"
        )
        proc = self._merge(
            repo,
            os.environ.copy(),
            "--yes",
            "--exclude-ref",
            "origin/claude/a",
            "--exclude-ref",
            "origin/claude/b",
        )
        assert (proc.returncode, proc.stderr) == (
            3,
            "ERROR: the tip of every unmerged branch is WIP or held (listed above);"
            " --include-wip-ref <ref> merges one anyway\n",
        )
        assert (
            "    excluding origin/claude/h, whose tip is WIP or held: H held for review\n"
            "    excluding origin/claude/w, whose tip is WIP or held: WIP: x\n"
        ) in proc.stdout
        assert not (repo / ".worktrees").exists()

    @pytest.mark.parametrize(
        ("subject", "left_out"),
        [
            ("WIP: Kanodia 2016 anti-TfR/BACE1 bispecific QSP model (cyno)", True),
            ("Kanodia 2016 held for author query on Table 2 DegC", True),
            ("wip checkpoint", True),
            ("WIP", True),
            ("Model parked on hold until the supplement arrives", True),
            ("DO NOT MERGE: scratch", True),
            ("Add W 2016 model", False),
            ("WIPE the stale cache", False),
            ("Doses withheld for toxicity", False),
            ("Hold-out validation of the W 2016 model", False),
        ],
    )
    def test_which_subjects_mark_a_branch(self, repo: Path, subject: str, left_out: bool) -> None:
        """WIP at the start, and "held for", "on hold" or "DO NOT MERGE" as
        words anywhere; "held for" inside "withheld for" is not one."""
        push_task_branch(repo, "claude/w", WIP_MODEL, subject)
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--dry-run")
        assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
        assert (
            f"    excluding origin/claude/w, whose tip is WIP or held: {subject}\n" in proc.stdout
        ) is left_out
        assert ("claude/w" in [row[0] for row in _survey_rows(proc.stdout)]) is not left_out

    def test_finish_lists_what_the_run_left_out(self, repo: Path, tmp_path: Path) -> None:
        """The run stops at the vignettes; the PR text --finish prints lists
        the WIP branch from the run's record."""
        push_task_branch(repo, "claude/w", WIP_MODEL, "Kanodia 2016 held for author query")
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": DYING_VALIDATOR}))
        proc = self._merge(repo, env, "--yes", "--skip-r-regen", "--skip-check", "--skip-push")
        assert proc.returncode == 8, proc.stdout + proc.stderr
        done = self._merge(repo, env, "--finish", "--skip-vignettes", "--skip-push")
        assert done.returncode == 0, done.stdout + done.stderr
        assert _not_included("`claude/w`: Kanodia 2016 held for author query") in done.stdout


AGE_SECTION = (
    "\n## Age\n\n### AGE (**canonical for age**)\n\n- **Example models:** `Base_2000_y.R` (age).\n"
)
FOO_A = "\n### FOO (**canonical for foo**)\n\n- **Notes:** Alpha note.\n- **Example models:** `Fa_2020_a.R` (a).\n"
FOO_B = (
    "\n### FOO (**canonical for foo**)\n\n- **Notes:** Beta note, the longer one.\n"
    "- **Example models:** `Fb_2021_b.R` (b).\n"
)


SOURCE_TREE = ".github/scripts/run-source-tree-tests.R"
# What the stub Rscript prints for the source-tree tests: testthat's running
# counts, rewritten in place with carriage returns, then a 3.3-style and an
# earlier-style header, the final count and the script's own tally.
SOURCE_TREE_FAILING = (
    "[ FAIL 0 | WARN 0 | SKIP 0 | PASS 1 ]\r[ FAIL 1 | WARN 0 | SKIP 0 | PASS 2 ]\r"
    "FAILURE: 'test-naming.R:12:3' ------\nlhill_dr is registered but unused.\n\n"
    "── Error (test-navbar.R:4:1): every navbar link resolves ──\nno article\n\n"
    "[ FAIL 2 | WARN 0 | SKIP 0 | PASS 3 ]\n\n5 tests in 2 of 2 files: 1 failed, 1 errored,"
    " 0 skipped\n"
)
SOURCE_TREE_PASSING = (
    "[ FAIL 0 | WARN 0 | SKIP 0 | PASS 3 ]\r[ FAIL 0 | WARN 0 | SKIP 0 | PASS 5 ]\n\n"
    "5 tests in 2 of 2 files: 0 failed, 0 errored, 0 skipped\n"
)


def _stub_rscript(log: Path, flags: Path) -> str:
    """An Rscript that writes each R stage it is asked for to ``log``, in
    order. A stage fails while ``flags/fail-<stage>`` exists. The
    regeneration writes man/modeldb.Rd (an edit when the branch has it) and
    creates data/modeldb.rda; the source-tree tests print the environment
    and directory they ran in, then SOURCE_TREE_PASSING or _FAILING; the
    vignette validator writes its command line to ``<log>.args`` and records
    one vignette."""
    stages = ("regen", "sourcetree", "check", "vig")
    flag = {stage: shlex.quote(str(flags / f"fail-{stage}")) for stage in stages}
    out = shlex.quote(str(log))
    failing = shlex.quote(SOURCE_TREE_FAILING)
    passing = shlex.quote(SOURCE_TREE_PASSING)
    return f"""#!/bin/bash
case "$*" in
  *buildModelDb*)
    echo regen >> {out}
    if [[ -e {flag["regen"]} ]]; then echo "Error: a convention check failed"; exit 1; fi
    mkdir -p man data
    echo "regenerated" > man/modeldb.Rd
    echo "new" > data/modeldb.rda ;;
  *run-source-tree-tests.R*)
    echo sourcetree >> {out}
    echo "NOT_CRAN=$NOT_CRAN NLMIXR2LIB_REQUIRE_SOURCE_TREE=$NLMIXR2LIB_REQUIRE_SOURCE_TREE $*"
    echo "in $PWD"
    if [[ -e {flag["sourcetree"]} ]]; then printf '%s' {failing}; exit 1; fi
    printf '%s' {passing} ;;
  *devtools::check*)
    echo check >> {out}
    if [[ -e {flag["check"]} ]]; then echo "Error: check failed"; exit 1; fi ;;
  *verify_vignettes_parallel.R*)
    echo vignettes >> {out}
    echo "$*" >> {out}.args
    while [[ $# -gt 0 ]]; do [[ "$1" == --results ]] && results="$2"; shift; done
    if [[ -e {flag["vig"]} ]]; then
      echo '{{"ok":false,"file":"x.Rmd"}}' > "$results"; echo "[FAIL] x.Rmd"; exit 1
    fi
    echo '{{"ok":true,"file":"x.Rmd"}}' > "$results"
    echo "SUMMARY: 1 ok / 0 failed / 1 total" ;;
esac
"""


def _printed_after(stderr: str, lead: str) -> list[str]:
    """The command on the line after the one ending in ``lead``, as words."""
    lines = stderr.splitlines()
    return shlex.split(lines[next(i for i, line in enumerate(lines) if line.endswith(lead)) + 1])


class TestMergeBranchesHandUnion:
    """claude/fa and claude/fb each register FOO, worded differently and in
    different places, so -X theirs keeps both copies and the dedup collapses
    them into claude/fb's, the longer."""

    @pytest.fixture
    def hand_repo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER + AGE_SECTION})
        fa = BASE_REGISTER + FOO_A + AGE_SECTION
        push_task_branch(repo, "claude/fa", {REGISTER: fa}, "Add Fa 2020 model")
        fb = BASE_REGISTER + AGE_SECTION + FOO_B
        push_task_branch(repo, "claude/fb", {REGISTER: fb}, "Add Fb 2021 model")
        return repo

    @staticmethod
    def _run(
        repo: Path, *flags: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            *flags,
            env=env,
        )

    @staticmethod
    def _report(wt: Path) -> Path:
        return Path(
            git(wt, "rev-parse", "--path-format=absolute", "--git-path", "hand-union-report.md")
        )

    @staticmethod
    def _printed_finish(stderr: str) -> list[str]:
        """The --finish command the STOP message prints, as words."""
        return shlex.split(stderr.rstrip("\n").splitlines()[-1])

    def test_a_hand_union_stops_before_the_push_and_finish_completes_it(
        self, hand_repo: Path
    ) -> None:
        """Every step but the push runs; the register is collapsed and
        committed, the dropped wording is only in the report, and the command
        the message prints pushes once the hand union is committed. --finish
        without --hand-union-done prints the report and pushes nothing."""
        proc = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        report = self._report(wt)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        finish = (
            f"bash {shlex.quote(str(MERGE_BRANCHES))} --repo {shlex.quote(str(hand_repo))}"
            f" --branch-name {CONSOLIDATION} --finish"
        )
        assert proc.stderr.endswith(
            "\n"
            "STOP: every step but the push ran, but a repair set wording aside: copies of\n"
            "  a canonical, or of a model's annotation, worded differently. The register\n"
            "  keeps one wording; each other is in\n"
            f"    {report}\n"
            "  (it goes with the worktree, git worktree remove, so copy it to keep it).\n"
            f"  1. In the worktree {wt}, union that wording into the register\n"
            "     by hand, keeping each source's attribution, and commit.\n"
            "  2. Then push the branch and print the PR text:\n"
            f"     {finish} --hand-union-done\n"
        )
        assert (
            f"# HAND UNION NEEDED in {REGISTER}: ### FOO: the copies differ in Notes; collapsed,"
            f" the dropped wording is in {report}\n"
        ) in proc.stderr
        assert "NOTE: a hand union is still pending" not in proc.stderr
        assert "(placement) OK" in proc.stdout
        assert "==> Pushing" not in proc.stdout
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) == ""
        assert git(wt, "status", "--porcelain") == ""
        collapsed = BASE_REGISTER + AGE_SECTION + FOO_B.replace("(b).", "(b), `Fa_2020_a.R` (a).")
        assert (wt / REGISTER).read_text() == collapsed
        assert (
            "In the register:\n\n````\n- **Notes:** Beta note, the longer one.\n````\n\n"
            "In a dropped copy:\n\n````\n- **Notes:** Alpha note.\n````\n"
        ) in report.read_text()
        assert "Alpha note" not in collapsed

        unioned = collapsed.replace("the longer one.", "the longer one. Alpha note.")
        (wt / REGISTER).write_text(unioned)
        printed = self._printed_finish(proc.stderr)
        refused = run(*printed)
        assert (refused.returncode, refused.stderr) == (
            3,
            f"ERROR: --finish: {wt} has uncommitted changes:\n"
            f"     M {REGISTER}\n"
            "  Commit what belongs on the branch and discard the rest (a step that failed\n"
            "  or was interrupted can leave partial output), then run --finish again.\n",
        )
        git(wt, "commit", "-qam", "Union the FOO notes by hand")

        unconfirmed = run(*shlex.split(finish))
        assert unconfirmed.returncode == 9, unconfirmed.stdout + unconfirmed.stderr
        assert unconfirmed.stderr == (
            report.read_text() + "\nSTOP: the hand-union report above is not empty:\n"
            f"    {report}\n"
            f"  Union its wording into the register in {wt}, reconcile any contribution\n"
            "  it lists as missing, and commit, then run\n"
            f"     {finish} --hand-union-done\n"
        )
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) == ""

        done = run(*printed)
        assert done.returncode == 0, done.stdout + done.stderr
        assert f"==> Finishing {CONSOLIDATION} in {wt}\n" in done.stdout
        assert f"    hand union confirmed (--hand-union-done); the report stays at {report}\n" in (
            done.stdout
        )
        assert f"==> Pushing {CONSOLIDATION} to origin\n" in done.stdout
        assert "\nMerge 2 claude/* branches (2 new models)\n" in done.stdout
        pushed = git(hand_repo, "ls-remote", "origin", f"refs/heads/{CONSOLIDATION}").split()[0]
        assert pushed == git(wt, "rev-parse", "HEAD")
        assert git(wt, "show", f"{pushed}:{REGISTER}") + "\n" == unioned

    def test_a_later_failure_names_the_pending_report(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """A gate that fails after the dedup names the pending report and points
        at --finish, which will not push past it, rather than at a manual push."""
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": DYING_VALIDATOR}))
        proc = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", env=env)
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 8, proc.stdout + proc.stderr
        assert "push manually" not in proc.stderr
        assert proc.stderr.endswith(
            "Fix the failing vignettes (or the underlying model .R files, or the\n"
            "validator's setup) and commit, then run\n"
            f"     bash {shlex.quote(str(MERGE_BRANCHES))} --repo {shlex.quote(str(hand_repo))}"
            f" --branch-name {CONSOLIDATION} --finish\n"
            "which runs the validation again before the push.\n"
            "\n"
            "NOTE: a hand union is still pending. The wording the register lacks is in\n"
            f"    {self._report(wt)}\n"
            "  Union it into the register and commit before the push; the report goes\n"
            "  with the worktree (git worktree remove), so copy it elsewhere to keep it.\n"
        )

    def test_a_rerun_over_the_worktree_names_its_report(self, hand_repo: Path) -> None:
        first = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        assert first.returncode == 9, first.stderr
        again = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        assert again.returncode == 3
        assert (
            f"ERROR: worktree already exists at {wt}\n"
            "  It holds a hand-union report, which removing it deletes; finish that run\n"
            "  with --finish, or copy the report first:\n"
            f"    {self._report(wt)}\n"
        ) in again.stderr

    def test_finish_needs_the_worktree(self, hand_repo: Path) -> None:
        proc = self._run(hand_repo, "--finish")
        assert (proc.returncode, proc.stderr) == (
            3,
            f"ERROR: --finish: no worktree at {hand_repo}/.worktrees/{CONSOLIDATION};"
            " run without --finish first.\n",
        )

    def test_finish_refuses_a_duplicate_left_in_the_register(self, hand_repo: Path) -> None:
        """A hand union that put a second copy back is caught before the push."""
        stop = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        assert stop.returncode == 9, stop.stdout + stop.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        (wt / REGISTER).write_text((wt / REGISTER).read_text() + FOO_A)
        git(wt, "commit", "-qam", "Put Fa's copy of FOO back by hand")
        proc = run(*self._printed_finish(stop.stderr))
        assert proc.returncode == 5, proc.stdout + proc.stderr
        assert proc.stderr.endswith(f"ERROR: duplicate canonical headers remain in {REGISTER}.\n")
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) == ""
        assert wt.is_dir()

    def test_finish_refuses_a_register_the_base_has_and_the_worktree_lost(
        self, hand_repo: Path
    ) -> None:
        """A register the base has and the worktree lacks stops the push."""
        stop = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        assert stop.returncode == 9, stop.stdout + stop.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        git(wt, "rm", "-q", REGISTER)
        git(wt, "commit", "-qm", "lose the register")
        proc = run(*self._printed_finish(stop.stderr))
        assert (proc.returncode, proc.stderr.splitlines()[-1]) == (
            5,
            f"ERROR: {REGISTER} is on origin/main but missing from the worktree; restore it"
            " before the push.",
        )

    def test_a_dedup_that_crashes_stops_the_run(self, hand_repo: Path, tmp_path: Path) -> None:
        failing = (
            '#!/bin/bash\ncase "$1" in */dedup_canonical_headers.py) exit 1 ;; esac\n'
            f'exec {sys.executable} "$@"\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"python3": failing}))
        proc = self._run(
            hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes", env=env
        )
        assert (proc.returncode, proc.stderr.splitlines()[-1]) == (
            5,
            f"ERROR: dedup_canonical_headers.py crashed on {REGISTER} (exit 1); see its output"
            " above.",
        )
        assert "hand union" not in proc.stderr.lower()

    def test_the_copy_main_has_is_kept_so_the_revert_check_stays_quiet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """claude/late, cut before main registered FOO, registers it too, at more
        length. The dedup keeps main's copy and reports the branch's wording, so
        the revert check finds nothing of main's reverted and the run stops for
        the hand union (exit 9)."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER + AGE_SECTION})
        late = BASE_REGISTER + AGE_SECTION + FOO_B
        push_task_branch(repo, "claude/late", {REGISTER: late}, "Add Fb 2021 model")
        main = BASE_REGISTER + FOO_A + AGE_SECTION
        update_main(repo, {REGISTER: main}, "Register FOO")
        proc = self._run(repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 9, proc.stdout + proc.stderr
        assert "(reverts) OK" in proc.stdout
        assert (wt / REGISTER).read_text() == BASE_REGISTER + FOO_A.replace(
            "(a).", "(a), `Fb_2021_b.R` (b)."
        ) + AGE_SECTION
        assert "- **Notes:** Beta note, the longer one.\n" in self._report(wt).read_text()

    def test_a_wrapped_field_the_dedup_adds_to_is_no_revert(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Main's FOO lists its models over two lines. The dedup keeps main's
        copy and adds claude/late's model to the second line; the revert check
        reads the field whole, so it finds nothing of main's gone."""
        wrapped = FOO_A.replace("(a).", "(a),\n  `Fa2_2020_a.R` (a2).")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER + AGE_SECTION})
        late = BASE_REGISTER + AGE_SECTION + FOO_B
        push_task_branch(repo, "claude/late", {REGISTER: late}, "Add Fb 2021 model")
        update_main(repo, {REGISTER: BASE_REGISTER + wrapped + AGE_SECTION}, "Register FOO")
        proc = self._run(repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 9, proc.stdout + proc.stderr
        assert "(reverts) OK" in proc.stdout
        assert (wt / REGISTER).read_text() == BASE_REGISTER + wrapped.replace(
            "(a2).", "(a2), `Fb_2021_b.R` (b)."
        ) + AGE_SECTION

    def test_the_union_and_the_restore_add_to_the_same_report(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """claude/long and claude/short annotate N differently on the WT line;
        claude/one and claude/two add TWICE in different words and claude/zap
        overwrites the region after them. The report holds the union's
        set-aside note and the restore's other copy."""
        twice = "\n### TWICE (**canonical for twice**)\n\n- **Notes:** {}\n"
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER + AGE_SECTION})
        for name, note in (("long", "(a longer note on N)"), ("short", "(short)")):
            text = _with_models(f"`N_2020_n.R` {note}") + AGE_SECTION
            push_task_branch(repo, f"claude/{name}", {REGISTER: text}, f"Add N ({name})")
        for name, words in (("one", "First wording."), ("two", "Second wording, longer.")):
            text = BASE_REGISTER + AGE_SECTION + twice.format(words)
            push_task_branch(repo, f"claude/{name}", {REGISTER: text}, f"Register TWICE ({name})")
        zap = BASE_REGISTER + AGE_SECTION + "\n### ZAP (**canonical for zap**)\n"
        push_task_branch(repo, "claude/zap", {REGISTER: zap}, "Register ZAP")
        proc = self._run(repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 9, proc.stdout + proc.stderr
        report = self._report(wt).read_text()
        assert "In a merged copy:\n\n````\n`N_2020_n.R` (short)\n````\n" in report
        assert "In that copy:\n\n````\n### TWICE (**canonical for twice**)\n" in report

    def _r_env(self, tmp_path: Path, fail: str | None = None) -> tuple[dict[str, str], Path, Path]:
        """The stub Rscript on PATH, its log, and its flag directory, with
        ``fail-<fail>`` set when given."""
        log, flags = tmp_path / "r-stages.log", tmp_path / "flags"
        flags.mkdir()
        if fail:
            (flags / f"fail-{fail}").touch()
        bin_dir = _bin_dir(tmp_path, "bin", {"Rscript": _stub_rscript(log, flags)})
        return _env_with_first(bin_dir), log, flags

    def test_finish_runs_the_stages_a_failed_regen_left(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """The regeneration fails: the run stops (exit 5) and says to run
        --finish, which runs the regeneration, check and the vignettes, in
        that order, and then pushes."""
        env, log, flags = self._r_env(tmp_path, fail="regen")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 5, proc.stdout + proc.stderr
        assert "ERROR: the registry regeneration failed (its last output is above).\n" in (
            proc.stderr
        )
        assert log.read_text() == "regen\n"
        finish = _printed_after(proc.stderr, "and commit, then run")
        assert finish[-1] == "--finish"
        (flags / "fail-regen").unlink()
        done = run(*finish, "--hand-union-done", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\nregen\ncheck\nvignettes\n"
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) != ""

    @pytest.mark.parametrize(
        ("edit", "again"),
        [
            (None, ""),
            ("register", "regen\ncheck\n"),
            ("model", "regen\ncheck\nvignettes\n"),
        ],
        ids=["no-new-commit", "register-only", "model"],
    )
    def test_finish_runs_again_what_a_new_commit_puts_out_of_date(
        self, hand_repo: Path, tmp_path: Path, edit: str | None, again: str
    ) -> None:
        """Every stage completed before the stop. A commit after it makes
        --finish regenerate and check again, since both read the registers and
        the artifacts must match the tree pushed; the vignettes run again only
        when the commit touched something other than the run's registers."""
        env, log, _ = self._r_env(tmp_path)
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        assert log.read_text() == "regen\ncheck\nvignettes\n"
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        if edit == "register":
            text = (wt / REGISTER).read_text()
            (wt / REGISTER).write_text(
                text.replace("the longer one.", "the longer one. Alpha note.")
            )
            git(wt, "commit", "-qam", "Union the FOO notes by hand")
        elif edit == "model":
            (wt / "inst" / "modeldb").mkdir(parents=True, exist_ok=True)
            (wt / "inst" / "modeldb" / "F_2020_f.R").write_text("# F\n")
            git(wt, "add", "-A")
            git(wt, "commit", "-qm", "Fix a model by hand")
        done = run(*self._printed_finish(proc.stderr), env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\ncheck\nvignettes\n" + again

    def test_a_vignette_renamed_onto_a_register_path_is_validated_again(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """Rename detection would name only the register path the vignette
        became; read without it, the vignette path is a change too."""
        update_main(hand_repo, {"vignettes/articles/a.Rmd": "a vignette\n"}, "Ship a vignette")
        env, log, _ = self._r_env(tmp_path)
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        git(wt, "mv", "vignettes/articles/a.Rmd", "inst/references/parameter-names.md")
        git(wt, "commit", "-qm", "Move the vignette")
        done = run(*self._printed_finish(proc.stderr), env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\ncheck\nvignettes\nregen\ncheck\nvignettes\n"

    def test_a_diff_that_fails_stops_finish(self, hand_repo: Path, tmp_path: Path) -> None:
        """Whether the vignettes are out of date is read from a diff; when it
        fails, --finish stops rather than take the vignettes for current."""
        env, _, _ = self._r_env(tmp_path)
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        (wt / "inst" / "modeldb").mkdir(parents=True, exist_ok=True)
        (wt / "inst" / "modeldb" / "F_2020_f.R").write_text("# F\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "Fix a model by hand")
        real = shutil.which("git")
        assert real is not None
        fake = (
            '#!/bin/bash\ncase "$*" in *"diff -z --no-renames"*) exit 128 ;; esac\n'
            f'exec {shlex.quote(real)} "$@"\n'
        )
        failing = {**env, "PATH": f"{_bin_dir(tmp_path, 'gitbin', {'git': fake})}:{env['PATH']}"}
        done = run(*self._printed_finish(proc.stderr), env=failing)
        assert done.returncode == 5, done.stdout + done.stderr
        assert "ERROR: cannot tell whether the vignettes are out of date: git diff" in done.stderr
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) == ""

    def test_finish_checks_again_after_a_fix_for_the_vignettes(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """Check passed, then the vignettes failed; the fix is a model edit.
        --finish runs check again on it, not only the vignettes."""
        env, log, flags = self._r_env(tmp_path, fail="vig")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 8, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        (wt / "inst" / "modeldb").mkdir(parents=True, exist_ok=True)
        (wt / "inst" / "modeldb" / "F_2020_f.R").write_text("# F, fixed\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "Fix the model the vignette runs")
        (flags / "fail-vig").unlink()
        finish = _printed_after(proc.stderr, "and commit, then run")
        done = run(*finish, "--hand-union-done", "--skip-push", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\ncheck\nvignettes\nregen\ncheck\nvignettes\n"

    def test_finish_keeps_the_runs_skips_and_takes_its_own(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """A stage the run skipped stays skipped without the flag being given
        again; a --skip-* given to --finish skips a stage still pending."""
        env, log, flags = self._r_env(tmp_path, fail="regen")
        proc = self._run(hand_repo, "--yes", "--skip-vignettes", env=env)
        assert proc.returncode == 5, proc.stdout + proc.stderr
        (flags / "fail-regen").unlink()
        done = run(
            *_printed_after(proc.stderr, "and commit, then run"),
            "--hand-union-done",
            "--skip-check",
            env=env,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\nregen\n"
        assert "    (check: skipped with --skip-check on --finish)\n" in done.stdout
        assert "    (vignettes: skipped with --skip-vignettes on the run)\n" in done.stdout

    def test_finish_refuses_a_pending_stage_without_rscript(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        env, _, _ = self._r_env(tmp_path, fail="regen")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 5, proc.stdout + proc.stderr
        finish = _printed_after(proc.stderr, "and commit, then run")
        refused = run(*finish, "--hand-union-done", env=_env_without(tmp_path, "Rscript"))
        assert refused.returncode == 3, refused.stdout + refused.stderr
        assert refused.stderr.endswith(
            f"ERROR: Rscript is not on PATH, and these stages are still pending on {CONSOLIDATION}:"
            " regen, check, vignettes. Install R and run --finish again, or add --skip-r-regen"
            " --skip-check --skip-vignettes to push without them.\n"
        )
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) == ""

    def test_a_stop_after_a_gate_does_not_confirm_the_hand_union(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """The vignettes fail with a hand union pending. Their stop prints the
        bare --finish, so an operator who fixes only the vignette and runs it
        is stopped at the unconfirmed report (exit 9), not pushed past it."""
        env, _, flags = self._r_env(tmp_path, fail="vig")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 8, proc.stdout + proc.stderr
        finish = _printed_after(proc.stderr, "and commit, then run")
        assert "--hand-union-done" not in finish
        (flags / "fail-vig").unlink()
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        (wt / "inst").mkdir(exist_ok=True)
        (wt / "inst" / "fix.txt").write_text("fixed\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "Fix the vignette")
        refused = run(*finish, env=env)
        assert refused.returncode == 9, refused.stdout + refused.stderr
        assert "STOP: the hand-union report above is not empty:\n" in refused.stderr
        assert git(hand_repo, "ls-remote", "origin", CONSOLIDATION) == ""

    def test_a_regeneration_that_only_creates_files_is_committed(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """The branch has no man/ or data/, so the regeneration only creates
        files; both are committed, and the vignette files stay in the git
        directory: the worktree is clean at the stop."""
        env, _, _ = self._r_env(tmp_path)
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        assert git(wt, "show", "HEAD:man/modeldb.Rd") == "regenerated"
        assert git(wt, "show", "HEAD:data/modeldb.rda") == "new"
        assert git(wt, "status", "--porcelain") == ""
        log = git(wt, "rev-parse", "--path-format=absolute", "--git-path", "vignette-build.log")
        assert Path(log.strip()).read_text() == "SUMMARY: 1 ok / 0 failed / 1 total\n"

    def test_a_regeneration_after_the_vignettes_commits_like_the_first(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """The vignettes fail; a fix is committed and --finish regenerates
        again. The vignette files left nothing in the worktree, so it is not
        taken for dirty and every artifact is committed."""
        env, _, flags = self._r_env(tmp_path, fail="vig")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 8, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        (wt / "inst").mkdir(exist_ok=True)
        (wt / "inst" / "fix.txt").write_text("fixed\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "Fix the vignette")
        (flags / "fail-vig").unlink()
        finish = _printed_after(proc.stderr, "and commit, then run")
        done = run(*finish, "--hand-union-done", "--skip-push", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "WARN: worktree was already dirty" not in done.stdout
        assert git(wt, "status", "--porcelain") == ""

    def test_finish_regenerates_once_and_commits_what_it_wrote(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """The regeneration edits a tracked file and creates one: --finish
        commits both, records the commit after it, and a second --finish does
        not regenerate again."""
        update_main(hand_repo, {"man/modeldb.Rd": "old\n"}, "Ship the registry docs")
        env, log, flags = self._r_env(tmp_path, fail="regen")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 5, proc.stdout + proc.stderr
        finish = _printed_after(proc.stderr, "and commit, then run")
        (flags / "fail-regen").unlink()
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        for _ in range(2):
            done = run(*finish, "--hand-union-done", "--skip-push", env=env)
            assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\nregen\ncheck\nvignettes\n"
        assert git(wt, "show", "HEAD:man/modeldb.Rd") == "regenerated"
        assert git(wt, "show", "HEAD:data/modeldb.rda") == "new"
        assert git(wt, "status", "--porcelain") == ""

    @pytest.mark.parametrize("ran", [True, False], ids=["ran", "skipped"])
    def test_the_pr_text_says_which_r_steps_ran(
        self, hand_repo: Path, tmp_path: Path, ran: bool
    ) -> None:
        env, _, _ = self._r_env(tmp_path)
        skips = [] if ran else ["--skip-r-regen", "--skip-check", "--skip-vignettes"]
        proc = self._run(hand_repo, "--yes", *skips, env=env)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        done = run(*self._printed_finish(proc.stderr), env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        check = '`devtools::check(error_on = "error", args = "--no-build-vignettes")`'
        if ran:
            lines = [
                "After the merges, the registry regeneration ran:",
                f"- [x] {check} passed before the push",
                "- [x] Every vignette under `vignettes/articles/` rendered before the push",
            ]
        else:
            lines = [
                "The registry regeneration was skipped with --skip-r-regen on the run; run it"
                " before merging:",
                f"- [ ] {check} (skipped with --skip-check on the run; run it before merging)",
                "- [ ] Every vignette under `vignettes/articles/` renders (skipped with"
                " --skip-vignettes on the run; run verify_vignettes_parallel.R before merging)",
            ]
        for line in lines:
            assert f"\n{line}\n" in done.stdout, line
        assert "already run; passed pre-push" not in done.stdout

    def test_the_pr_text_does_not_claim_a_step_skipped_on_a_changed_tree(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """Every step ran, then a model fix was committed and --finish skipped
        the regeneration and check. The PR text and --finish's lines say both
        were skipped and their last run is out of date; the vignettes, run
        again, passed."""
        env, log, _ = self._r_env(tmp_path)
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 9, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        ran_at = git(wt, "rev-parse", "HEAD").strip()[:12]
        (wt / "inst" / "modeldb").mkdir(parents=True, exist_ok=True)
        (wt / "inst" / "modeldb" / "F_2020_f.R").write_text("# F, fixed\n")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "Fix a model by hand")
        done = run(*self._printed_finish(proc.stderr), "--skip-r-regen", "--skip-check", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\ncheck\nvignettes\nvignettes\n"
        stale = f"the last run, at {ran_at}, is out of date"
        check = '`devtools::check(error_on = "error", args = "--no-build-vignettes")`'
        for line in (
            f"    (regen: skipped with --skip-r-regen on --finish; {stale})",
            f"    (check: skipped with --skip-check on --finish; {stale})",
            f"The registry regeneration was skipped with --skip-r-regen on --finish; {stale};"
            " run it before merging:",
            f"- [ ] {check} (skipped with --skip-check on --finish; {stale}; run it before"
            " merging)",
            "- [x] Every vignette under `vignettes/articles/` rendered before the push",
        ):
            assert f"\n{line}\n" in done.stdout, line
        assert "still pending" not in done.stdout

    def test_a_stray_file_before_the_regeneration_stops_the_run(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """Every step commits its own work, so a file left in the worktree before
        the regeneration is no step's output: the run names it and stops
        rather than commit it with the regenerated artifacts."""
        stray = (
            '#!/bin/bash\ncase "$*" in *verify_no_base_reverts.py*) echo x > stray.txt ;; esac\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        env, log, _ = self._r_env(tmp_path)
        env = {**env, "PATH": f"{_bin_dir(tmp_path, 'pybin', {'python3': stray})}:{env['PATH']}"}
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 5, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        assert (
            "ERROR: the worktree is not clean before the regeneration, whose commit would\n"
            "  take these along:\n"
            "    ?? stray.txt\n"
            f"  Commit what belongs on the branch and discard the rest in {wt}, then run\n"
        ) in proc.stderr
        assert not log.exists()

    def test_hand_union_done_goes_with_finish(self, hand_repo: Path) -> None:
        proc = self._run(hand_repo, "--yes", "--hand-union-done")
        assert (proc.returncode, proc.stderr) == (
            2,
            "ERROR: --hand-union-done goes with --finish or --fold-in\n",
        )

    def test_finish_and_fold_in_do_not_go_together(self, hand_repo: Path) -> None:
        proc = self._run(hand_repo, "--finish", "--fold-in")
        assert (proc.returncode, proc.stderr) == (
            2,
            "ERROR: --finish completes a round and --fold-in starts one; give one of them\n",
        )

    def test_a_confirmed_finish_whose_push_fails_says_nothing_of_a_pending_union(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        proc = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes")
        assert proc.returncode == 9, proc.stderr
        shutil.rmtree(tmp_path / "origin.git")
        printed = self._printed_finish(proc.stderr)
        done = run(*printed)
        assert done.returncode == 7, done.stdout + done.stderr
        assert "hand union is still pending" not in done.stderr
        assert done.stderr.endswith(
            "ERROR: push failed. Fix the remote or the network, then run\n"
            f"     {' '.join(printed)}\n"
        )

    def test_finish_refuses_a_run_that_stopped_before_its_repairs(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """The restore crashed, so a repair never ran; --finish does not redo
        repairs, so it refuses rather than push a half-repaired merge."""
        crash = (
            '#!/bin/bash\ncase "$1" in */restore_dropped_sections.py) exit 2 ;; esac\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"python3": crash}))
        proc = self._run(
            hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes", env=env
        )
        assert proc.returncode == 5, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        refused = self._run(hand_repo, "--finish")
        assert (refused.returncode, refused.stderr) == (
            3,
            f"ERROR: --finish: the run that made {wt} stopped before its repairs completed,"
            " which --finish does not redo; re-run on a fresh --branch-name.\n"
            "\nNOTE: this run's repairs did not complete, so --finish cannot complete it;\n"
            "  re-run on a fresh --branch-name, copying its hand-union report first if you\n"
            "  want it:\n"
            f"    {self._report(wt)}\n",
        )

    def test_finish_lists_partial_output_a_failed_step_left(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        env, _, _ = self._r_env(tmp_path, fail="regen")
        proc = self._run(hand_repo, "--yes", env=env)
        assert proc.returncode == 5, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        (wt / "inst").mkdir(exist_ok=True)
        (wt / "inst" / "partial.txt").write_text("half\n")
        refused = run(*_printed_after(proc.stderr, "and commit, then run"), env=env)
        assert refused.returncode == 3, refused.stdout + refused.stderr
        assert refused.stderr == (
            f"ERROR: --finish: {wt} has uncommitted changes:\n"
            "    ?? inst/partial.txt\n"
            "  Commit what belongs on the branch and discard the rest (a step that failed\n"
            "  or was interrupted can leave partial output), then run --finish again.\n"
        )

    def test_an_interrupt_after_the_repairs_says_how_to_finish(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """A TERM during check, after the repairs completed, still exits 143,
        and says that --finish completes the run."""
        killer = (
            '#!/bin/bash\ncase "$*" in *devtools::check*) kill -TERM "$PPID"; sleep 1 ;; esac\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": killer}))
        proc = self._run(hand_repo, "--yes", "--skip-r-regen", "--skip-vignettes", env=env)
        assert proc.returncode == 143, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        assert (
            "\nInterrupted. The repairs had completed: commit or discard any partial output\n"
            f"in {wt}, then run\n"
            f"     bash {shlex.quote(str(MERGE_BRANCHES))} --repo {shlex.quote(str(hand_repo))}"
            f" --branch-name {CONSOLIDATION} --finish\n"
        ) in proc.stderr

    def test_a_run_killed_during_its_repairs_says_to_run_it_again(
        self, hand_repo: Path, tmp_path: Path
    ) -> None:
        """A TERM (or Ctrl-C) during the restore, with a hand union pending,
        exits with its own status, and the EXIT trap says the run cannot be
        finished, naming the report to copy, rather than to union it."""
        killer = (
            '#!/bin/bash\ncase "$1" in */restore_dropped_sections.py) kill -TERM "$PPID"; exit 0 ;;'
            f' esac\nexec {sys.executable} "$@"\n'
        )
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"python3": killer}))
        proc = self._run(
            hand_repo, "--yes", "--skip-r-regen", "--skip-check", "--skip-vignettes", env=env
        )
        assert proc.returncode == 143, proc.stdout + proc.stderr
        wt = hand_repo / ".worktrees" / CONSOLIDATION
        assert proc.stderr.endswith(
            "\nNOTE: this run's repairs did not complete, so --finish cannot complete it;\n"
            "  re-run on a fresh --branch-name, copying its hand-union report first if you\n"
            "  want it:\n"
            f"    {self._report(wt)}\n"
        )
        assert "a hand union is still pending" not in proc.stderr
        assert "Interrupted." not in proc.stderr

    @pytest.mark.parametrize(
        "registers",
        [
            ("--no-register-files",),
            ("--no-register-files", "--register-file", "refs/comp names.md"),
        ],
        ids=["none", "custom"],
    )
    def test_finish_uses_the_runs_registers_and_the_report_accumulates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registers: tuple[str, ...]
    ) -> None:
        """A custom union file and register: both hand unions are in one report,
        and the printed --finish, which names neither, checks both: it reads
        the run's recorded inputs."""
        union_file = "refs/covariates.md"
        comp = "refs/comp names.md"
        comp_base = "## Compartments\n\n### depot (**dosing compartment**)\n\n- **Role:** state.\n"
        bar = "\n### BAR (**canonical for bar**)\n\n- **Role:** {role}\n- **Example models:** `{m}` (x).\n"
        repo = new_repo(
            tmp_path, monkeypatch, {union_file: BASE_REGISTER + AGE_SECTION, comp: comp_base}
        )
        files_a = {
            union_file: BASE_REGISTER + FOO_A + AGE_SECTION,
            comp: comp_base.replace(
                "\n### depot", bar.format(role="a.", m="Fa_2020_a.R") + "\n### depot"
            ),
        }
        files_b = {
            union_file: BASE_REGISTER + AGE_SECTION + FOO_B,
            comp: comp_base + bar.format(role="b, the longer role.", m="Fb_2021_b.R"),
        }
        push_task_branch(repo, "claude/fa", files_a, "Add Fa 2020 model")
        push_task_branch(repo, "claude/fb", files_b, "Add Fb 2021 model")
        proc = self._run(
            repo,
            "--yes",
            "--skip-r-regen",
            "--skip-check",
            "--skip-vignettes",
            "--union-file",
            union_file,
            *registers,
        )
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 9, proc.stdout + proc.stderr
        printed = self._printed_finish(proc.stderr)
        assert printed[printed.index("--branch-name") + 2 :] == ["--finish", "--hand-union-done"]
        report = self._report(wt).read_text()
        assert f"# Hand union needed in {union_file}\n" in report
        assert (f"# Hand union needed in {comp}\n" in report) == (comp in registers)
        done = run(*printed)
        assert done.returncode == 0, done.stdout + done.stderr
        assert f"# clean (no whole-file duplicate canonicals): {union_file}\n" in done.stderr
        assert (f"# clean (no per-##-section duplicate canonicals): {comp}\n" in done.stderr) == (
            comp in registers
        )
        assert git(repo, "ls-remote", "origin", f"refs/heads/{CONSOLIDATION}") != ""


class TestVignetteLibs:
    """--vignette-libs reaches verify_vignettes_parallel.R as --libs, from a
    run and from the --finish and --fold-in that read it back. The stub
    Rscript writes each validator command line to ``<log>.args``."""

    @staticmethod
    def _r_env(tmp_path: Path, fail: str | None = None) -> tuple[dict[str, str], Path, Path]:
        log, flags = tmp_path / "r-stages.log", tmp_path / "flags"
        flags.mkdir()
        if fail:
            (flags / f"fail-{fail}").touch()
        bin_dir = _bin_dir(tmp_path, "bin", {"Rscript": _stub_rscript(log, flags)})
        return _env_with_first(bin_dir), log, flags

    @staticmethod
    def _merge(
        repo: Path, env: dict[str, str], *flags: str | Path, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            "--skip-push",
            *flags,
            env=env,
            cwd=cwd,
        )

    @staticmethod
    def _libs_given(log: Path) -> list[list[str]]:
        """``--libs`` and its value in each validator command line, in
        order; ``[]`` for a line without it."""
        given = []
        for line in Path(f"{log}.args").read_text().splitlines():
            words = shlex.split(line)
            at = words.index("--libs") if "--libs" in words else len(words)
            given.append(words[at : at + 2])
        return given

    @staticmethod
    def _inputs(repo: Path) -> str:
        wt = repo / ".worktrees" / CONSOLIDATION
        path = git(wt, "rev-parse", "--path-format=absolute", "--git-path", "merge-inputs")
        return Path(path.strip()).read_text()

    def test_a_run_passes_them_and_finish_reuses_them(self, repo: Path, tmp_path: Path) -> None:
        """A relative path is read from where the run started and recorded
        absolute; the run stops at the vignettes, a --finish given another
        library is refused, and one given none renders with the recorded one
        and names it in the PR text."""
        libs, other = tmp_path / "ci-lib", tmp_path / "other-lib"
        libs.mkdir()
        other.mkdir()
        env, log, flags = self._r_env(tmp_path, fail="vig")
        proc = self._merge(repo, env, "--yes", "--vignette-libs", "ci-lib", cwd=tmp_path)
        assert proc.returncode == 8, proc.stdout + proc.stderr
        assert f"s/vignette  libs={libs}\n" in proc.stdout
        assert self._libs_given(log) == [["--libs", str(libs)]]
        assert f"pattern\torigin/claude/*\nvignette-libs\t{libs}\n" in self._inputs(repo)
        refused = self._merge(repo, env, "--finish", "--vignette-libs", other)
        assert (refused.returncode, refused.stderr) == (
            2,
            f"ERROR: --finish uses the run's --vignette-libs {libs}; --vignette-libs {other}"
            " conflicts with it.\n",
        )
        (flags / "fail-vig").unlink()
        done = self._merge(repo, env, "--finish")
        assert done.returncode == 0, done.stdout + done.stderr
        assert self._libs_given(log) == [["--libs", str(libs)], ["--libs", str(libs)]]
        assert (
            "\n- [x] Every vignette under `vignettes/articles/` rendered before the push, with"
            f" `{libs}` first on the library path (`--vignette-libs`)\n"
        ) in done.stdout

    def test_a_fold_in_reuses_them_and_refuses_others(self, repo: Path, tmp_path: Path) -> None:
        """The round before's value: given again it is no conflict, a
        different one exits 2 before anything is merged."""
        libs, other = tmp_path / "ci-lib", tmp_path / "other-lib"
        libs.mkdir()
        other.mkdir()
        env, log, _ = self._r_env(tmp_path)
        first = self._merge(repo, env, "--yes", "--vignette-libs", libs)
        assert first.returncode == 0, first.stdout + first.stderr
        push_task_branch(repo, "claude/c", {"inst/modeldb/C_2022_c.R": "# C\n"}, "Add C 2022")
        refused = self._merge(repo, env, "--fold-in", "--yes", "--vignette-libs", other)
        assert (refused.returncode, refused.stderr) == (
            2,
            f"ERROR: --fold-in uses the run's --vignette-libs {libs}; --vignette-libs {other}"
            " conflicts with it.\n",
        )
        again = self._merge(repo, env, "--fold-in", "--yes", "--vignette-libs", libs)
        assert again.returncode == 0, again.stdout + again.stderr
        assert self._libs_given(log) == [["--libs", str(libs)], ["--libs", str(libs)]]
        assert f"\nvignette-libs\t{libs}\n" in self._inputs(repo)

    def test_without_them_no_libs_reach_the_gate(self, repo: Path, tmp_path: Path) -> None:
        """And a --finish of that run may not add them: the vignettes it
        would not run again were rendered without them."""
        env, log, _ = self._r_env(tmp_path)
        proc = self._merge(repo, env, "--yes")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert self._libs_given(log) == [[]]
        assert "vignette-libs" not in self._inputs(repo)
        assert "rendered before the push\n" in proc.stdout
        refused = self._merge(repo, env, "--finish", "--vignette-libs", tmp_path)
        assert (refused.returncode, refused.stderr) == (
            2,
            "ERROR: --finish uses the run's --vignette-libs (none); --vignette-libs"
            f" {tmp_path} conflicts with it.\n",
        )

    @pytest.mark.parametrize("value", ["missing", "", ":"], ids=["missing", "empty", "colon"])
    def test_a_value_that_names_no_directory_exits_2(
        self, repo: Path, tmp_path: Path, value: str
    ) -> None:
        """Checked before anything is fetched or created: a typo must not
        render against the wrong rxode2."""
        given = str(tmp_path / value) if value == "missing" else value
        proc = run("bash", MERGE_BRANCHES, "--repo", repo, "--vignette-libs", given)
        message = (
            f"ERROR: --vignette-libs names {given}, which is not a directory\n"
            if value == "missing"
            else f"ERROR: --vignette-libs '{given}' names no library\n"
        )
        assert (proc.returncode, proc.stdout, proc.stderr) == (2, "", message)
        assert not (repo / ".worktrees").exists()


RENAME = "data-raw/rename-covariate-effect-prefix.R"


class TestRenameStep:
    """Step 7 first runs the repository's rename script, so a branch from
    before the rename reaches the regeneration with current names. The stub
    Rscript edits claude/a's model the way the script would."""

    @staticmethod
    def _env(tmp_path: Path, rename: str) -> tuple[dict[str, str], Path]:
        log, flags = tmp_path / "r-stages.log", tmp_path / "flags"
        flags.mkdir()
        lead, rest = _stub_rscript(log, flags).split("\n", 1)
        stub = (
            f"{lead}\nif [[ $1 == {RENAME} ]]; then\n"
            f"  echo rename >> {shlex.quote(str(log))}\n{rename}\nfi\n{rest}"
        )
        return _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": stub})), log

    @staticmethod
    def _run(repo: Path, env: dict[str, str], *flags: str) -> subprocess.CompletedProcess[str]:
        skips = ("--skip-check", "--skip-vignettes", "--skip-push")
        return run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            *skips,
            *flags,
            env=env,
        )

    def test_the_rename_is_committed_before_the_regeneration(
        self, repo: Path, tmp_path: Path
    ) -> None:
        update_main(repo, {RENAME: "# stand-in\n"}, "Rename e_ to cov_")
        env, log = self._env(tmp_path, "  echo 'cov_wt_cl' > renamed.R; exit 0")
        proc = self._run(repo, env, "--yes")
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert log.read_text() == "rename\nregen\n"
        assert "    committed the renames: 1 file(s)\n" in proc.stdout
        assert git(wt, "log", "-2", "--format=%s").splitlines()[1] == (
            "Rename covariate effects of merged branches to the current prefix"
        )
        assert git(wt, "show", "--format=", "--name-only", "HEAD~1").split() == ["renamed.R"]
        assert git(wt, "status", "--porcelain") == ""

    def test_nothing_to_rename_makes_no_commit(self, repo: Path, tmp_path: Path) -> None:
        update_main(repo, {RENAME: "# stand-in\n"}, "Rename e_ to cov_")
        env, log = self._env(tmp_path, "  exit 0")
        proc = self._run(repo, env, "--yes")
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert log.read_text() == "rename\nregen\n"
        assert "Rename covariate effects" not in git(wt, "log", "--format=%s")

    def test_a_repository_without_the_script_skips_it(self, repo: Path, tmp_path: Path) -> None:
        env, log = self._env(tmp_path, "  exit 1")
        proc = self._run(repo, env, "--yes")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert log.read_text() == "regen\n"
        assert "==> Renaming" not in proc.stdout

    def test_a_failure_stops_before_the_regeneration_and_finish_runs_it_again(
        self, repo: Path, tmp_path: Path
    ) -> None:
        update_main(repo, {RENAME: "# stand-in\n"}, "Rename e_ to cov_")
        fixed = tmp_path / "fixed"
        env, log = self._env(
            tmp_path,
            f"  [[ -e {shlex.quote(str(fixed))} ]] && exit 0\n"
            "  echo 'Error: both spellings exist' >&2; exit 1",
        )
        proc = self._run(repo, env, "--yes")
        assert proc.returncode == 5, proc.stdout + proc.stderr
        assert "Error: both spellings exist" in proc.stdout
        assert f"ERROR: {RENAME} failed (its last output is above)." in proc.stderr
        assert log.read_text() == "rename\n"
        fixed.touch()
        finish = self._run(repo, env, "--finish")
        assert finish.returncode == 0, finish.stdout + finish.stderr
        assert log.read_text() == "rename\nrename\nregen\n"


class TestSourceTreeStage:
    """Step 8a: the repository's run-source-tree-tests.R, after the
    regeneration and before check. ``st_repo`` is the claude/a + claude/b
    repository with the script on main, so the consolidation has it; the
    stub Rscript stands in for R."""

    @pytest.fixture
    def st_repo(self, repo: Path) -> Path:
        update_main(repo, {SOURCE_TREE: "# stand-in; the stub Rscript runs the tests\n"}, "CI")
        return repo

    @staticmethod
    def _r_env(tmp_path: Path, fail: str | None = None) -> tuple[dict[str, str], Path, Path]:
        log, flags = tmp_path / "r-stages.log", tmp_path / "flags"
        flags.mkdir()
        if fail:
            (flags / f"fail-{fail}").touch()
        bin_dir = _bin_dir(tmp_path, "bin", {"Rscript": _stub_rscript(log, flags)})
        return _env_with_first(bin_dir), log, flags

    @staticmethod
    def _run(repo: Path, env: dict[str, str], *flags: str) -> subprocess.CompletedProcess[str]:
        return run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--yes",
            "--skip-push",
            "--branch-name",
            CONSOLIDATION,
            *flags,
            env=env,
        )

    @staticmethod
    def _finish(repo: Path) -> list[str]:
        """The bare --finish every stop after the repairs prints."""
        return [
            "bash",
            str(MERGE_BRANCHES),
            "--repo",
            str(repo),
            "--branch-name",
            CONSOLIDATION,
            "--finish",
        ]

    @staticmethod
    def _log_path(wt: Path) -> Path:
        return Path(
            git(wt, "rev-parse", "--path-format=absolute", "--git-path", "source-tree-tests.log")
        )

    @pytest.mark.parametrize("present", [True, False], ids=["script", "no-script"])
    def test_runs_between_the_regeneration_and_check_when_the_script_exists(
        self, repo: Path, tmp_path: Path, present: bool
    ) -> None:
        """From the worktree, with the two variables CI's job relies on; the
        console gets the final count and the tally, the full log stays in the
        git directory. Without the script the stage is a one-line note, and
        the PR text has no line for it."""
        if present:
            update_main(repo, {SOURCE_TREE: "# stand-in\n"}, "CI")
        env, log, _ = self._r_env(tmp_path)
        proc = self._run(repo, env)
        wt = repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 0, proc.stdout + proc.stderr
        if not present:
            assert log.read_text() == "regen\ncheck\nvignettes\n"
            assert (
                f"\n==> Source-tree tests: {SOURCE_TREE} is not in this repository; skipping.\n"
                "\n==> Running devtools::check"
            ) in proc.stdout
            assert "source-tree tests (" not in proc.stdout
            assert not self._log_path(wt).exists()
            return
        assert log.read_text() == "regen\nsourcetree\ncheck\nvignettes\n"
        assert (
            f"\n==> Running the source-tree tests ({SOURCE_TREE})\n"
            "    [ FAIL 0 | WARN 0 | SKIP 0 | PASS 5 ]\n"
            "    5 tests in 2 of 2 files: 0 failed, 0 errored, 0 skipped\n"
            "    source-tree tests passed\n"
            "\n==> Running devtools::check"
        ) in proc.stdout
        # Bytes, so the carriage returns are not read as newlines.
        assert self._log_path(wt).read_bytes().decode() == (
            f"NOT_CRAN=true NLMIXR2LIB_REQUIRE_SOURCE_TREE=true {SOURCE_TREE}\n"
            f"in {wt}\n" + SOURCE_TREE_PASSING
        )
        assert (
            f"\n- [x] The source-tree tests (`{SOURCE_TREE}`) passed before the push\n"
            '- [x] `devtools::check(error_on = "error", args = "--no-build-vignettes")` passed'
        ) in proc.stdout
        assert git(wt, "status", "--porcelain") == ""

    def test_a_failure_stops_the_run_with_exit_10_and_finish_runs_it_again(
        self, st_repo: Path, tmp_path: Path
    ) -> None:
        """Check and the vignettes do not run; the console shows each header,
        the last of the running counts and the tally, and the message names
        the log, which leaves the worktree clean for --finish."""
        env, log, flags = self._r_env(tmp_path, fail="sourcetree")
        proc = self._run(st_repo, env)
        wt = st_repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 10, proc.stdout + proc.stderr
        assert log.read_text() == "regen\nsourcetree\n"
        assert proc.stdout.endswith(
            f"\n==> Running the source-tree tests ({SOURCE_TREE})\n"
            "    FAILURE: 'test-naming.R:12:3' ------\n"
            "    ── Error (test-navbar.R:4:1): every navbar link resolves ──\n"
            "    [ FAIL 2 | WARN 0 | SKIP 0 | PASS 3 ]\n"
            "    5 tests in 2 of 2 files: 1 failed, 1 errored, 0 skipped\n"
        )
        assert proc.stderr.endswith(
            "\nERROR: the source-tree tests failed (exit 1; the failures are listed above).\n"
            f"  Full log: {self._log_path(wt)}\n"
            f"  Fix them in {wt} and commit, then run\n"
            f"     {shlex.join(self._finish(st_repo))}\n"
            "  which runs them again, and every later stage still pending, before the push.\n"
        )
        assert self._log_path(wt).read_bytes().decode().endswith(SOURCE_TREE_FAILING)
        assert git(wt, "status", "--porcelain") == ""
        (flags / "fail-sourcetree").unlink()
        done = run(*self._finish(st_repo), "--skip-push", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\nsourcetree\nsourcetree\ncheck\nvignettes\n"

    def test_a_crash_before_any_result_shows_the_logs_last_lines(
        self, st_repo: Path, tmp_path: Path
    ) -> None:
        """A script that dies before testthat reports prints no count to
        pick out; the message shows the end of the log instead."""
        crash = "#!/bin/bash\necho \"Error: there is no package called 'testthat'\"\nexit 1\n"
        env = _env_with_first(_bin_dir(tmp_path, "bin", {"Rscript": crash}))
        proc = self._run(st_repo, env, "--skip-r-regen")
        wt = st_repo / ".worktrees" / CONSOLIDATION
        assert proc.returncode == 10, proc.stdout + proc.stderr
        assert (
            "\nERROR: the source-tree tests exited 1 without a test result. The log's last lines:\n"
            "    Error: there is no package called 'testthat'\n"
            f"  Full log: {self._log_path(wt)}\n"
        ) in proc.stderr

    def test_skip_source_tree_is_kept_on_finish(self, st_repo: Path, tmp_path: Path) -> None:
        """The run skips the stage and stops at check; --finish, not told
        again, skips it too, and the PR text says the tests did not run."""
        env, log, flags = self._r_env(tmp_path, fail="check")
        proc = self._run(st_repo, env, "--skip-source-tree")
        assert proc.returncode == 6, proc.stdout + proc.stderr
        assert log.read_text() == "regen\ncheck\n"
        assert "source-tree" not in proc.stdout
        (flags / "fail-check").unlink()
        done = run(*self._finish(st_repo), "--skip-push", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == "regen\ncheck\ncheck\nvignettes\n"
        assert "    (sourcetree: skipped with --skip-source-tree on the run)\n" in done.stdout
        assert (
            f"\n- [ ] The source-tree tests (`{SOURCE_TREE}`) pass (skipped with"
            " --skip-source-tree on the run; run them before merging)\n"
        ) in done.stdout

    def test_a_commit_after_a_pass_puts_the_stage_out_of_date(
        self, st_repo: Path, tmp_path: Path
    ) -> None:
        """With nothing new committed --finish leaves it standing; a commit
        that touches only a register runs it again with the regeneration and
        check, though not the vignettes."""
        env, log, _ = self._r_env(tmp_path)
        proc = self._run(st_repo, env)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        wt = st_repo / ".worktrees" / CONSOLIDATION
        passed_at = git(wt, "rev-parse", "HEAD").strip()
        again = run(*self._finish(st_repo), "--skip-push", env=env)
        assert again.returncode == 0, again.stdout + again.stderr
        assert log.read_text() == "regen\nsourcetree\ncheck\nvignettes\n"
        assert f"    (sourcetree: completed at {passed_at[:12]})\n" in again.stdout
        (wt / REGISTER).write_text((wt / REGISTER).read_text() + "\nA note added by hand.\n")
        git(wt, "commit", "-qam", "Edit the register by hand")
        done = run(*self._finish(st_repo), "--skip-push", env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert log.read_text() == (
            "regen\nsourcetree\ncheck\nvignettes\n" + "regen\nsourcetree\ncheck\n"
        )

    @pytest.mark.parametrize(
        ("skips", "flags"),
        [
            ((), "--skip-r-regen, --skip-source-tree, --skip-check and --skip-vignettes"),
            (("--skip-r-regen", "--skip-check", "--skip-vignettes"), "--skip-source-tree"),
            (("--skip-r-regen", "--skip-source-tree", "--skip-check", "--skip-vignettes"), None),
        ],
        ids=["all", "source-tree-only", "none"],
    )
    def test_without_rscript_the_script_on_the_base_needs_its_skip(
        self, st_repo: Path, tmp_path: Path, skips: tuple[str, ...], flags: str | None
    ) -> None:
        """The pre-flight names the flag of every R step still enabled; with
        each skipped the run needs no R."""
        proc = self._run(st_repo, _env_without(tmp_path, "Rscript"), *skips)
        if flags is None:
            assert proc.returncode == 0, proc.stdout + proc.stderr
            return
        assert (proc.returncode, proc.stderr) == (
            3,
            f"ERROR: Rscript is not on PATH. Install R, or pass {flags} and run those steps"
            " elsewhere.\n",
        )
        assert not (st_repo / ".worktrees").exists()


class TestVerifyBranchContributions:
    """merge_branches.sh runs this one directly, so these tests do too."""

    def test_parses(self) -> None:
        proc = run("bash", "-n", VERIFY_CONTRIBUTIONS)
        assert (proc.returncode, proc.stderr) == (0, "")

    def test_help(self) -> None:
        proc = run(VERIFY_CONTRIBUTIONS, "--help")
        assert (proc.returncode, proc.stderr) == (0, "")
        assert proc.stdout.startswith(
            "Verify no per-branch model contributions were lost from a structured-\n"
        )
        assert "\nUsage:\n  verify_branch_contributions.sh [OPTIONS]\n" in proc.stdout

    def test_branch_is_required(self) -> None:
        proc = run(VERIFY_CONTRIBUTIONS)
        assert (proc.returncode, proc.stderr) == (2, "ERROR: (verifier) --branch is required\n")

    def test_unknown_argument_exits_2(self) -> None:
        proc = run(VERIFY_CONTRIBUTIONS, "--no-such-flag")
        assert (proc.returncode, proc.stderr) == (2, "unknown arg: --no-such-flag\n")

    def test_empty_file_disables_it(self) -> None:
        proc = run(VERIFY_CONTRIBUTIONS, "--branch", CONSOLIDATION, "--file", "")
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")

    def test_reports_the_model_and_block_the_merge_dropped(
        self, repo: Path, worktree: Path
    ) -> None:
        """All three checks fail on the post-merge file, in one report."""
        proc = run(VERIFY_CONTRIBUTIONS, *_verifier_args(repo))
        assert (proc.returncode, proc.stderr) == (1, "")
        filename_report = (
            "\n"
            f"ERROR: (verifier) 1 branch(es) have *.R contributions missing from {REGISTER}:\n"
            "    claude/a: `A_2020_a.R`\n"
        )
        footer = (
            "\n"
            f"    Worktree left at: {worktree}\n"
            "    File each missing entry by hand, under the canonical and section the branch\n"
            "    gave it, and commit.\n"
        )
        assert proc.stdout == filename_report + SECTION_REPORT + PLACEMENT_REPORT + footer

    def test_a_branch_adding_no_model_name_does_not_stop_it(
        self, repo: Path, worktree: Path
    ) -> None:
        """A grep with no match under pipefail used to end the run: exit 1, no output."""
        push_task_branch(repo, "claude/prose", {REGISTER: BASE_REGISTER + "\nA note.\n"}, "prose")
        git(repo, "fetch", "-q", "origin")
        proc = run(VERIFY_CONTRIBUTIONS, *_verifier_args(repo))
        assert (proc.returncode, proc.stderr) == (1, "")
        assert proc.stdout.startswith(
            "\n"
            f"ERROR: (verifier) 1 branch(es) have *.R contributions missing from {REGISTER}:\n"
            "    claude/a: `A_2020_a.R`\n"
        )

    def test_a_file_the_worktree_lacks_is_skipped(self, shared_repo: Path) -> None:
        proc = run(
            VERIFY_CONTRIBUTIONS, "--repo", shared_repo, "--branch", CONSOLIDATION, "--file", "x.md"
        )
        merged = shared_repo / ".worktrees" / CONSOLIDATION / "x.md"
        assert (proc.returncode, proc.stderr) == (0, "")
        assert proc.stdout == f"    (verifier) merged file not present at {merged}; skipping.\n"

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (
                ["--base", "origin/nope"],
                "--base 'origin/nope' does not resolve to a commit in {repo}",
            ),
            (["--branch", "nope"], "--branch 'nope' does not resolve to a commit in {repo}"),
            (
                ["--branch", "parked"],
                "no worktree for --branch 'parked' at {repo}/.worktrees/parked",
            ),
            (
                ["--pattern", "origin/none/*"],
                "no branch matches --pattern 'origin/none/*' and no --extra-ref was given;"
                " nothing to verify",
            ),
            (
                ["--extra-ref", "origin/nope"],
                "--extra-ref 'origin/nope' does not resolve to a commit in {repo}",
            ),
            (["--file"], "--file needs a value"),
        ],
        ids=["base", "branch", "no-worktree", "no-match", "extra-ref", "no-value"],
    )
    def test_inputs_that_cannot_be_right_exit_2(
        self, args: list[str], message: str, shared_repo: Path
    ) -> None:
        """Each of these used to check less than it said, or nothing, and exit 0."""
        proc = run(
            VERIFY_CONTRIBUTIONS,
            "--repo",
            shared_repo,
            "--branch",
            CONSOLIDATION,
            "--file",
            REGISTER,
            *args,
        )
        assert (proc.returncode, proc.stdout) == (2, "")
        assert proc.stderr == f"ERROR: (verifier) {message.format(repo=shared_repo)}\n"

    def test_missing_python3_exits_2(self, shared_repo: Path, tmp_path: Path) -> None:
        """It used to skip the header and placement checks and report OK."""
        proc = run(
            VERIFY_CONTRIBUTIONS,
            "--repo",
            shared_repo,
            "--branch",
            CONSOLIDATION,
            "--file",
            REGISTER,
            env=_env_without(tmp_path, "python3"),
        )
        assert (proc.returncode, proc.stdout, proc.stderr) == (
            2,
            "",
            "ERROR: (verifier) python3 is not on PATH, so the header and placement checks"
            " cannot run\n",
        )


@pytest.mark.parametrize(
    "script",
    [
        "dedup_canonical_headers.py",
        "merge_set.py",
        "restore_dropped_sections.py",
        "union_merge_lines.py",
        "union_merge_news.py",
        "verify_added_lines.py",
        "verify_no_base_reverts.py",
        "verify_register_placement.py",
        "verify_section_headers.py",
    ],
)
def test_python_helper_help(script: str) -> None:
    proc = run_helper(script, "--help")
    assert (proc.returncode, proc.stderr) == (0, "")
    assert proc.stdout.startswith(f"usage: {script} [-h]")


def test_section_headers_reports_the_dropped_block(repo: Path, worktree: Path) -> None:
    proc = run_helper("verify_section_headers.py", *_verifier_args(repo))
    assert (proc.returncode, proc.stdout, proc.stderr) == (1, SECTION_REPORT, "")


class TestRegisterPlacement:
    def test_reports_each_pair_the_merge_dropped(self, repo: Path, worktree: Path) -> None:
        """The WT pair is lost even though the WT block itself survived."""
        proc = run_helper("verify_register_placement.py", *_verifier_args(repo))
        assert (proc.returncode, proc.stdout, proc.stderr) == (1, PLACEMENT_REPORT, "")

    def test_unresolvable_branch_is_an_error_not_a_pass(self, shared_repo: Path) -> None:
        """Checked before anything can return early.

        With no worktree for the branch it used to report "merged file absent;
        skipping" and exit 0, never reaching this check.
        """
        proc = run_helper(
            "verify_register_placement.py",
            "--repo",
            shared_repo,
            "--branch",
            "no-such-branch",
            "--file",
            REGISTER,
        )
        assert (proc.returncode, proc.stdout) == (2, "")
        assert proc.stderr == (
            "ERROR: (placement) --branch 'no-such-branch' does not resolve to a commit in"
            f" {shared_repo}; refusing to report a vacuous pass.\n"
        )

    @pytest.mark.parametrize(
        ("block", "filed"),
        [
            ("- **Example models:** `A_2020_a.R` (refits the `B_2021_b.R` data).", {"A_2020_a.R"}),
            (
                "- **Example models:** `A_2020_a.R` and `B_2021_b.R` (y); `C_2022_c.R`.",
                {"A_2020_a.R", "B_2021_b.R", "C_2022_c.R"},
            ),
            (
                "- **Example models:** Fits of the chain: `A_2020_a.R` for the base case.",
                {"A_2020_a.R"},
            ),
            (
                "- **Example models:**\n  * `A_2020_a.R` -- star bullet.\n"
                "  - fitted in `B_2021_b.R` -- a bullet that opens with prose.",
                {"A_2020_a.R", "B_2021_b.R"},
            ),
            (
                "- **Example models:** `A_2020_a.R` (inline).\n  - `B_2021_b.R` -- under the inline list.",
                {"A_2020_a.R", "B_2021_b.R"},
            ),
            ("- **Source aliases:**\n  - `GENDER` -- used in `D_2023_d.R`.", set()),
            ("- **Notes:** Example models elsewhere cite `E_2024_e.R`.", set()),
        ],
        ids=[
            "mention-in-annotation",
            "and-semicolon",
            "prose-led",
            "sub-bullets",
            "sub-bullets-under-inline",
            "alias-mention",
            "notes-mention",
        ],
    )
    def test_a_model_is_filed_only_as_an_example_models_entry(
        self, block: str, filed: set[str]
    ) -> None:
        """A model named inside another entry's annotation, an alias bullet or
        Notes prose that says "Example models" is not filed there; one in a
        ``*`` bullet, or a bullet opening with prose, is."""
        placement = load_helper("verify_register_placement")
        text = f"## S\n\n### Q, Q2 (**canonical for q**)\n{block}\n\n### R (**r**)\n- **Type:** x\n"
        assert dict(placement.parse(text)) == ({"Q": filed, "Q2": filed} if filed else {})

    def test_a_model_left_only_in_another_entrys_annotation_is_reported(
        self, repo: Path, worktree: Path
    ) -> None:
        """The WT line lost claude/a's entry, and only claude/b's annotation still
        names its model: a mention is no filing, so the pair is reported."""
        mention = "`B_2021_b.R` (b note, refitting the `A_2020_a.R` data)"
        (worktree / REGISTER).write_text(_with_models(mention) + BMI_BLOCK + HT_BLOCK)
        proc = run_helper("verify_register_placement.py", *_verifier_args(repo))
        assert proc.returncode == 1, proc.stdout
        assert (
            "ERROR: (placement) 1 (canonical, model) pair(s) a branch recorded are NOT filed under"
            f" that canonical in {REGISTER}:\n"
            "    WT  <-  A_2020_a.R   (from claude/a)\n"
        ) in proc.stdout

    @pytest.mark.parametrize(
        ("merged_alias", "lost"),
        [
            ("", True),
            ("  - `BW`  --  used in `S_2020_s.R`\n", False),
            ("  * `BW` -- used in `S_2020_s.R`; also `BW_KG` in `T_2021_t.R`.\n", False),
        ],
        ids=["lost", "respaced", "said-more"],
    )
    def test_a_source_alias_a_branch_added_must_survive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, merged_alias: str, lost: bool
    ) -> None:
        """Each source-alias bullet a branch added is checked on its own, apart
        from any model it names. A merged bullet that holds the same words,
        respaced or inside a longer one (a hand union of two wordings), keeps
        it."""
        models = "(base model), `S_2020_s.R` (s)."
        with_alias = BASE_REGISTER.replace(
            "- **Example models:**",
            "- **Source aliases:**\n  - `BW` -- used in `S_2020_s.R`.\n- **Example models:**",
        ).replace("(base model).", models)
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER})
        push_task_branch(repo, "claude/s", {REGISTER: with_alias}, "Add S 2020 model")
        wt = consolidate(repo, ["origin/claude/s"], CONSOLIDATION)
        aliases = f"- **Source aliases:**\n{merged_alias}" if merged_alias else ""
        merged = BASE_REGISTER.replace("- **Example models:**", f"{aliases}- **Example models:**")
        (wt / REGISTER).write_text(merged.replace("(base model).", models))
        proc = run_helper("verify_register_placement.py", *_verifier_args(repo))
        if not lost:
            assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
            return
        assert proc.returncode == 1, proc.stdout
        assert proc.stdout.endswith(
            "\n"
            "ERROR: (placement) 1 source-alias bullet(s) a branch added are NOT under that"
            f" canonical in {REGISTER}:\n"
            "    WT  <-  `BW` -- used in `S_2020_s.R`.   (from claude/s)\n"
        )
        assert "(canonical, model)" not in proc.stdout

    def test_a_source_alias_is_kept_only_as_whole_words(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A merged bullet that holds the branch's bullet only inside a longer
        number ("120" in "1200") says something else, so the branch's bullet
        is reported as lost."""
        models = "(base model), `S_2020_s.R` (s)."
        bullet = "  - `CRCL` -- `S_2020_s.R`, capped at 120.\n"
        with_alias = BASE_REGISTER.replace(
            "- **Example models:**", f"- **Source aliases:**\n{bullet}- **Example models:**"
        ).replace("(base model).", models)
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER})
        push_task_branch(repo, "claude/s", {REGISTER: with_alias}, "Add S 2020 model")
        wt = consolidate(repo, ["origin/claude/s"], CONSOLIDATION)
        (wt / REGISTER).write_text(with_alias.replace("at 120.", "at 1200."))
        proc = run_helper("verify_register_placement.py", *_verifier_args(repo))
        assert proc.returncode == 1, proc.stdout
        assert proc.stdout.endswith(
            "\n"
            "ERROR: (placement) 1 source-alias bullet(s) a branch added are NOT under that"
            f" canonical in {REGISTER}:\n"
            "    WT  <-  `CRCL` -- `S_2020_s.R`, capped at 120.   (from claude/s)\n"
        )


# The helpers that read the consolidation worktree, and the prefix of their errors.
WORKTREE_HELPERS = {
    "verify_section_headers.py": "section-verifier",
    "verify_register_placement.py": "placement",
    "union_merge_lines.py": "union-merge",
    "restore_dropped_sections.py": "restore",
    "union_merge_news.py": "news",
    "verify_no_base_reverts.py": "reverts",
    "verify_added_lines.py": "lines",
}
# These find the worktree with `git worktree list`; the others at
# <repo>/.worktrees/<branch>.
_LISTED = {
    "restore_dropped_sections.py",
    "union_merge_news.py",
    "verify_no_base_reverts.py",
    "verify_added_lines.py",
}
_VERIFIERS = {
    "verify_section_headers.py",
    "verify_register_placement.py",
    "verify_no_base_reverts.py",
    "verify_added_lines.py",
}


def _bad_input_cases() -> Iterator[object]:
    for script, prefix in WORKTREE_HELPERS.items():
        no_match = "no branch matches --pattern 'origin/none/*' and no --extra-ref was given"
        if script in _VERIFIERS:
            no_match += "; nothing to verify"
        no_worktree = (
            "no worktree of {repo} has --branch 'parked' checked out"
            if script in _LISTED
            else "no worktree for --branch 'parked' at {repo}/.worktrees/parked"
        )
        branch = "--branch 'nope' does not resolve to a commit in {repo}"
        if script == "verify_register_placement.py":
            branch += "; refusing to report a vacuous pass."
        cases = {
            "branch": (["--branch", "nope"], branch),
            "no-worktree": (["--branch", "parked"], no_worktree),
            "no-match": (["--pattern", "origin/none/*"], no_match),
            "extra-ref": (
                ["--extra-ref", "origin/nope"],
                "--extra-ref 'origin/nope' does not resolve to a commit in {repo}",
            ),
            "base": (
                ["--base", "origin/nope"],
                "--base 'origin/nope' does not resolve to a commit in {repo}",
            ),
        }
        for case, (args, message) in cases.items():
            yield pytest.param(
                script, args, f"ERROR: ({prefix}) {message}\n", id=f"{script}-{case}"
            )


@pytest.mark.parametrize(("script", "args", "stderr"), list(_bad_input_cases()))
def test_worktree_helpers_refuse_inputs_that_cannot_be_right(
    script: str, args: list[str], stderr: str, shared_repo: Path
) -> None:
    """A wrong branch, base or pattern is exit 2, not a silent skip or pass.

    restore_dropped_sections.py and union_merge_news.py used to fall back to
    the main checkout when no worktree had --branch checked out, and would read
    and rewrite its file; restore also replaced a --pattern matching nothing
    with origin/claude/*.
    """
    main_copy = (shared_repo / REGISTER).read_text()
    proc = run_helper(
        script, "--repo", shared_repo, "--branch", CONSOLIDATION, "--file", REGISTER, *args
    )
    assert (proc.returncode, proc.stdout) == (2, "")
    assert proc.stderr == stderr.format(repo=shared_repo)
    assert (shared_repo / REGISTER).read_text() == main_copy


@pytest.mark.parametrize(
    ("script", "stdout", "stderr"),
    [
        (
            "verify_section_headers.py",
            "",
            "# (section-verifier) merged file not present at {f}; skipping.\n",
        ),
        (
            "verify_register_placement.py",
            "    (placement) merged file absent at {f}; skipping.\n",
            "",
        ),
        ("union_merge_lines.py", "", "# target file not present on branch: {f}\n"),
        (
            "restore_dropped_sections.py",
            f"x.md not present on {CONSOLIDATION}; nothing to do\n",
            "",
        ),
        ("union_merge_news.py", "x.md not present; nothing to do\n", ""),
        (
            "verify_no_base_reverts.py",
            "    (reverts) x.md is not on origin/main; nothing to check.\n",
            "",
        ),
        (
            "verify_added_lines.py",
            "    (lines) OK — every line a merged branch added to x.md is in the merge result\n",
            "",
        ),
    ],
)
def test_worktree_helpers_skip_a_file_the_worktree_lacks(
    script: str, stdout: str, stderr: str, shared_repo: Path
) -> None:
    """A repo without that register is legitimate: nothing to do, exit 0."""
    merged = shared_repo / ".worktrees" / CONSOLIDATION / "x.md"
    proc = run_helper(script, "--repo", shared_repo, "--branch", CONSOLIDATION, "--file", "x.md")
    assert (proc.returncode, proc.stdout, proc.stderr) == (
        0,
        stdout.format(f=merged),
        stderr.format(f=merged),
    )
    assert not merged.exists()


def test_the_section_verifier_reads_heading_names_as_the_dedup_does() -> None:
    """Every name a ``###`` heading declares, as heading_names reads it: a
    backticked pattern heading, a hyphenated name and each name of a
    multi-name heading."""
    sections = load_helper("verify_section_headers")
    text = (
        "## S\n\n### `prob_<endpoint>` (**x**)\n\n### CONMED_RTV-CC (**y**)\n\n### a, b (**z**)\n"
    )
    assert sections.extract_headers(text) == (
        {"S"},
        {"`prob_<endpoint>`", "CONMED_RTV-CC", "a", "b"},
    )


def test_union_merge_lines_restores_the_dropped_example_model(repo: Path, worktree: Path) -> None:
    """Merged order first, then each branch's new models, keeping each annotation."""
    merged = worktree / REGISTER
    proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
    assert (proc.returncode, proc.stdout) == (0, "")
    assert proc.stderr == (
        f"# branches touching {REGISTER}: 2\n"
        "#   - origin/claude/a\n"
        "#   - origin/claude/b\n"
        "# (cov, sub) buckets with entries: 3\n"
        "# total filename entries:           5\n"
        f"# wrote merged file: {merged}\n"
    )
    assert merged.read_text() == _with_models(B_ENTRY, A_ENTRY) + BMI_BLOCK


def test_union_then_restore_closes_everything_the_verifier_reported(
    repo: Path, worktree: Path
) -> None:
    """merge_branches.sh's repair steps, in its order, leave the verifier clean."""
    assert run_helper("union_merge_lines.py", *_verifier_args(repo)).returncode == 0
    proc = run_helper("restore_dropped_sections.py", *_verifier_args(repo))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (worktree / REGISTER).read_text() == REPAIRED

    proc = run(VERIFY_CONTRIBUTIONS, *_verifier_args(repo))
    assert (proc.returncode, proc.stderr) == (0, "")
    assert proc.stdout == VERIFIER_OK


def test_restore_takes_extra_refs(repo: Path, worktree: Path) -> None:
    """A hand-picked branch outside --pattern gets its dropped block back too.

    --extra-ref reached only the union-merger and the verifier before, so the
    restore never saw such a branch.
    """
    args = [*_verifier_args(repo), "--pattern", "origin/claude/b"]
    proc = run_helper("restore_dropped_sections.py", *args)
    assert (proc.returncode, proc.stdout) == (0, f"# no dropped canonicals in {REGISTER}\n")
    assert (worktree / REGISTER).read_text() == REGISTER_B

    proc = run_helper("restore_dropped_sections.py", *args, "--extra-ref", "origin/claude/a")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (worktree / REGISTER).read_text() == REGISTER_B + HT_BLOCK


def test_news_union_restores_the_dropped_bullet_and_takes_extra_refs(repo: Path) -> None:
    """union_merge_news.py's first end-to-end run in a test."""
    commit(repo, {"NEWS.md": "# development version\n\n- Add Base 2000 x model.\n"}, "news")
    git(repo, "push", "-q", "origin", "main")
    for name, year in (("c", "2022"), ("d", "2023")):
        news = f"# development version\n\n- Add {name.upper()} {year} {name} model.\n\n"
        push_task_branch(
            repo,
            f"claude/{name}",
            {
                "NEWS.md": news + "- Add Base 2000 x model.\n",
                f"inst/modeldb/{name.upper()}_{year}_{name}.R": "# model\n",
            },
            f"Add {name}",
        )
    wt = consolidate(repo, ["origin/claude/c", "origin/claude/d"], "news")
    merged = wt / "NEWS.md"
    assert "Add C 2022" not in merged.read_text(), "the fixture did not reproduce the loss"
    args = ["--repo", repo, "--branch", "news", "--pattern", "origin/claude/d"]

    proc = run_helper("union_merge_news.py", *args)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.endswith("# NEWS.md already complete; nothing to do\n")

    proc = run_helper("union_merge_news.py", *args, "--extra-ref", "origin/claude/c")
    assert proc.returncode == 0, proc.stderr
    assert merged.read_text() == (
        "# development version\n\n"
        "- Add D 2023 d model.\n\n"
        "- Add C 2022 c model.\n\n"
        "- Add Base 2000 x model.\n"
    )


def _empty_merge_set_message(prefix: str, suffix: str = "") -> str:
    return (
        f"ERROR: ({prefix}) no branch matching --pattern 'origin/claude/*' or given with"
        " --extra-ref is in the merge set of nothing: it merged none of them, or origin/main"
        f" already has them{suffix}\n"
    )


@pytest.mark.parametrize("script", sorted(WORKTREE_HELPERS))
def test_worktree_helpers_refuse_an_empty_merge_set(script: str, shared_repo: Path) -> None:
    """A consolidation that merged none of the refs leaves nothing to repair or check.

    Passing would be the vacuous pass a verifier must never give: the branch
    or the pattern is wrong.
    """
    main_copy = (shared_repo / REGISTER).read_text()
    proc = run_helper(script, "--repo", shared_repo, "--branch", "nothing", "--file", REGISTER)
    suffix = "; nothing to verify" if script in _VERIFIERS else ""
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert proc.stderr.endswith(_empty_merge_set_message(WORKTREE_HELPERS[script], suffix))
    # The gate says why: claude/a and claude/b were not merged into it.
    gate = "merge-set gate: skipped 2 branch(es) that nothing did not merge"
    assert (proc.stdout + proc.stderr).count(gate) == 1
    assert (shared_repo / REGISTER).read_text() == main_copy


def test_verify_contributions_refuses_an_empty_merge_set(shared_repo: Path) -> None:
    proc = run(
        VERIFY_CONTRIBUTIONS, "--repo", shared_repo, "--branch", "nothing", "--file", REGISTER
    )
    assert (proc.returncode, proc.stdout) == (2, "")
    assert proc.stderr == _empty_merge_set_message("merge-set") + (
        "ERROR: (verifier) merge_set.py could not compute the merge set of 'nothing'\n"
    )


def _sha(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", ref)


NAMES = (
    "plain.md",
    "with space.md",
    "new\nline.md",
    "-dash.md",
    "--also.md",
    "tab\tname.md",
    "gl[ob]*.md",
    "sub dir/in side.md",
    ":colon.md",
    "a\\b.md",
    "\u00fcn\u00ef.md",
    'quote".md',
)


@pytest.fixture(scope="module")
def odd_names(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repository holding a file under each name in NAMES (its text is its
    name), a symlink to plain.md, and a gitlink."""
    repo = tmp_path_factory.mktemp("odd") / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    for name in NAMES:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(name + "\n")
    (repo / "link").symlink_to("plain.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "files")
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},subm")
    git(repo, "commit", "-q", "-m", "gitlink")
    return repo


class TestReadFilePaths:
    """read_file takes a path relative to the repository root, whatever the
    directory it runs in, and reads every file name git can hold."""

    ms = load_helper("merge_set")

    @pytest.mark.parametrize("name", [n for n in NAMES if n[0] != ":" and "\\" not in n])
    def test_every_name_reads_as_written(self, odd_names: Path, name: str) -> None:
        assert self.ms.read_file(odd_names, "main", name) == name + "\n"

    @pytest.mark.parametrize(
        ("path", "text"),
        [
            ("./plain.md", "plain.md\n"),
            ("sub dir//in side.md", "sub dir/in side.md\n"),
            ("sub dir/../plain.md", "plain.md\n"),
            ("link", "plain.md"),
        ],
        ids=["dot-slash", "double-slash", "dot-dot-inside", "symlink"],
    )
    def test_a_path_is_read_as_git_would_name_it(
        self, odd_names: Path, path: str, text: str
    ) -> None:
        assert self.ms.read_file(odd_names, "main", path) == text

    @pytest.mark.parametrize(
        "path",
        ["nope.md", "plain.md/x", "*.md", "plain", "PLAIN.md"],
        ids=["absent", "through-a-file", "glob", "prefix", "case"],
    )
    def test_a_path_the_tree_lacks_is_absent(self, odd_names: Path, path: str) -> None:
        assert self.ms.read_file(odd_names, "main", path) is None

    @pytest.mark.parametrize(
        ("path", "message"),
        [
            ("", "an empty path names no file"),
            (".", "'.' names no file"),
            (":colon.md", "':colon.md' starts with ':', which git reads as pathspec magic"),
            ("sub dir/", "'sub dir/' names a directory, not a file"),
            ("plain.md/", "'plain.md/' names a directory, not a file"),
            ("../plain.md", "'../plain.md' is outside the repository"),
            ("sub dir/../../plain.md", "'sub dir/../../plain.md' is outside the repository"),
            ("/plain.md", "'/plain.md' is outside the repository"),
            ("sub dir", "sub dir at main is a tree, not a file"),
            ("subm", "subm at main is a commit, not a file"),
            ("a\\b.md", "'a\\\\b.md' holds a backslash; a path in git's trees uses '/'"),
            (
                "inst\\references\\x.md",
                "'inst\\\\references\\\\x.md' holds a backslash; a path in git's trees uses '/'",
            ),
            (
                "\\\\server\\share\\x.md",
                "'\\\\\\\\server\\\\share\\\\x.md' holds a backslash; a path in git's trees"
                " uses '/'",
            ),
            (
                "C:/x/y.md",
                "'C:/x/y.md' starts with a drive letter; give it relative to the repository",
            ),
        ],
        ids=[
            "empty",
            "dot",
            "colon",
            "dir-slash",
            "file-slash",
            "dot-dot",
            "dot-dot-deep",
            "absolute",
            "directory",
            "gitlink",
            "backslash-name",
            "windows-path",
            "unc-path",
            "drive-letter",
        ],
    )
    def test_a_path_that_names_no_file_is_an_error(
        self, odd_names: Path, path: str, message: str
    ) -> None:
        with pytest.raises(self.ms.GitError, match=re.escape(message)):
            self.ms.read_file(odd_names, "main", path)

    def test_a_root_relative_path_reads_from_a_subdirectory(self, odd_names: Path) -> None:
        assert self.ms.read_file(odd_names / "sub dir", "main", "plain.md") == "plain.md\n"


class TestMergeSet:
    """merge_set.py decides, for every helper, which refs a consolidation merged."""

    def test_read_file_reads_an_absent_path_as_absent(self, repo: Path) -> None:
        """No such path, a path through a file, and a file another ref removed
        are all None."""
        ms = load_helper("merge_set")
        git(repo, "checkout", "-q", "-b", "gone", "main")
        git(repo, "rm", "-q", REGISTER)
        git(repo, "commit", "-q", "-m", "remove the register")
        git(repo, "checkout", "-q", "main")
        assert ms.read_file(repo, "main", "no/such/file.md") is None
        assert ms.read_file(repo, "main", f"{REGISTER}/below") is None
        assert ms.read_file(repo, "gone", REGISTER) is None
        assert ms.read_file(repo, "main", REGISTER) == BASE_REGISTER

    def test_read_file_raises_for_a_directory(self, repo: Path) -> None:
        ms = load_helper("merge_set")
        with pytest.raises(ms.GitError, match="inst/references at main is a tree, not a file"):
            ms.read_file(repo, "main", "inst/references")

    @pytest.mark.parametrize(
        ("missing", "message"),
        [
            (f"main:{REGISTER}", "cat-file blob .* failed"),
            ("main:inst/references", "ls-tree --full-tree -z main -- .* failed"),
            ("main^{tree}", "ls-tree --full-tree -z main -- .* failed"),
        ],
        ids=["blob", "subtree", "root-tree"],
    )
    def test_read_file_raises_when_the_file_cannot_be_read(
        self, repo: Path, missing: str, message: str
    ) -> None:
        """A blob or a tree on the way that git cannot read is a GitError, not
        an absent file."""
        ms = load_helper("merge_set")
        oid = git(repo, "rev-parse", missing).strip()
        (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
        with pytest.raises(ms.GitError, match=message):
            ms.read_file(repo, "main", REGISTER)

    def test_prints_each_member_with_its_merged_commit_and_fork_point(
        self, shared_repo: Path
    ) -> None:
        """claude/merged is already on the base: not a member, and not worth a line."""
        proc = run_helper("merge_set.py", "--repo", shared_repo, "--branch", CONSOLIDATION)
        fork = _sha(shared_repo, "origin/main")
        a, b = _sha(shared_repo, "origin/claude/a"), _sha(shared_repo, "origin/claude/b")
        assert (proc.returncode, proc.stderr) == (0, "")
        assert proc.stdout == f"origin/claude/a {a} {fork}\norigin/claude/b {b} {fork}\n"

    def test_a_branch_left_out_is_skipped_and_one_that_moved_on_is_read_where_merged(
        self, repo: Path
    ) -> None:
        consolidate(repo, ["origin/claude/a"], CONSOLIDATION)
        merged = _sha(repo, "origin/claude/a")
        push_more(repo, "claude/a", {"inst/modeldb/A_2020_z.R": "# later\n"}, "Add A 2020 z")
        tip = _sha(repo, "origin/claude/a")
        args = ["--repo", repo, "--branch", CONSOLIDATION]
        proc = run_helper("merge_set.py", *args)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == f"origin/claude/a {merged} {_sha(repo, 'origin/main')}\n"
        assert proc.stderr == (
            "# merge-set gate: skipped 1 branch(es) that consolidation did not merge (left out"
            " with --exclude-ref, or pushed after the survey): origin/claude/b\n"
            "# merge-set gate: origin/claude/a moved on after consolidation merged it; reading"
            f" the merged commit {merged[:12]}, not its tip {tip[:12]}\n"
        )
        quiet = run_helper("merge_set.py", *args, "--quiet")
        assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, proc.stdout, "")

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (
                ["--base", "origin/nope"],
                "--base 'origin/nope' does not resolve to a commit in {repo}",
            ),
            (["--branch", "nope"], "--branch 'nope' does not resolve to a commit in {repo}"),
            (
                ["--pattern", "origin/none/*"],
                "no branch matches --pattern 'origin/none/*' and no --extra-ref was given",
            ),
        ],
        ids=["base", "branch", "no-match"],
    )
    def test_inputs_that_cannot_be_right_exit_2(
        self, args: list[str], message: str, shared_repo: Path
    ) -> None:
        proc = run_helper("merge_set.py", "--repo", shared_repo, "--branch", CONSOLIDATION, *args)
        assert (proc.returncode, proc.stdout) == (2, "")
        assert proc.stderr == f"ERROR: (merge-set) {message.format(repo=shared_repo)}\n"


C_ENTRY = "`C_2022_c.R` (c note)"
AGE_BLOCK = "\n### AGE (**canonical for age**)\n\n- **Example models:** `C_2022_c.R` (age).\n"


def _branch_left_out(repo: Path) -> None:
    """claude/c adds a model and a canonical of its own; the consolidation leaves it out."""
    push_task_branch(
        repo,
        "claude/c",
        {REGISTER: _with_models(C_ENTRY) + AGE_BLOCK, "inst/modeldb/C_2022_c.R": "# C\n"},
        "Add C 2022 model",
    )


LATER_BLOCK = "\n### LATER (**canonical pushed after the merge**)\n\n- **Example models:** `A_2020_z.R` (z).\n"


def _branch_moves_on(repo: Path) -> None:
    """claude/a, already merged, gets another model and canonical it was not merged with."""
    later = _with_models(A_ENTRY, "`A_2020_z.R` (z note)") + HT_BLOCK + LATER_BLOCK
    push_more(repo, "claude/a", {REGISTER: later}, "Add A 2020 z")


class TestMergeSetGate:
    """R1 of the 2026-09-29 fixes: every helper reads only what was merged.

    On that round the 18 branches left out with --exclude-ref put 8 orphan
    Example-models entries into covariate-columns.md, and the verifiers
    reported dozens of their contributions as missing.
    """

    def test_union_ignores_a_branch_left_out_and_what_a_branch_pushed_later(
        self, repo: Path, worktree: Path
    ) -> None:
        _branch_left_out(repo)
        _branch_moves_on(repo)
        git(repo, "fetch", "-q", "origin")
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert (proc.returncode, proc.stdout) == (0, ""), proc.stderr
        assert (worktree / REGISTER).read_text() == _with_models(B_ENTRY, A_ENTRY) + BMI_BLOCK
        assert proc.stderr.startswith(
            "# merge-set gate: skipped 1 branch(es) that consolidation did not merge (left out"
            " with --exclude-ref, or pushed after the survey): origin/claude/c\n"
            "# merge-set gate: origin/claude/a moved on after consolidation merged it;"
        )

    def test_verifiers_do_not_report_what_was_never_merged(
        self, repo: Path, worktree: Path
    ) -> None:
        """Both would fail every check: claude/c's model and AGE, and claude/a's LATER."""
        _branch_left_out(repo)
        _branch_moves_on(repo)
        git(repo, "fetch", "-q", "origin")
        assert run_helper("union_merge_lines.py", *_verifier_args(repo)).returncode == 0
        assert run_helper("restore_dropped_sections.py", *_verifier_args(repo)).returncode == 0
        assert (worktree / REGISTER).read_text() == REPAIRED

        proc = run(VERIFY_CONTRIBUTIONS, *_verifier_args(repo))
        assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
        a_merged = _sha(repo, "consolidation~1^2")  # claude/a was merged first, then claude/b
        gate = (
            "    (placement) merge-set gate: skipped 1 branch(es) that consolidation did not"
            " merge (left out with --exclude-ref, or pushed after the survey): origin/claude/c\n"
            "    (placement) merge-set gate: origin/claude/a moved on after consolidation merged"
            f" it; reading the merged commit {a_merged[:12]}, not its tip"
            f" {_sha(repo, 'origin/claude/a')[:12]}\n"
        )
        assert proc.stdout == gate + VERIFIER_OK


NAGY = "`Nagy_2017_x.R` (quartiles -- [BLQ, 3.02], (4.87, 8.56] log10 CFU)"
TRICKY_REGISTER = f"""\
# Covariate columns

## Body size

### WT (**canonical for body weight**)

- **Example models:** {NAGY}.............
- **Notes:** A "(" that never closes, as three real annotations have.

### HT (**canonical for height**)

- **Example models:**
  - `H_2020_h.R` (listed one per line).

### BMI (**canonical for body-mass index**)

- **Example models:** `B_2021_b.R` (b); `D_2021_d.R` (d). Reproduce it with `B_2021_b.R`.
"""


class TestUnionIsIdempotent:
    """R3: re-emitting a line the union adds nothing to must leave it byte for byte.

    The emitter used to rebuild every line as ", ".join(entries) + ".". Where
    an annotation opens a "(" it never closes, the parse ran to the end of the
    line, so the annotation took the final full stop and one more was appended:
    one per round, until three lines of nlmixr2lib's register ended in 13 or
    more. It also turned "; " into ", " and dropped prose after the last entry.
    """

    u = load_helper("union_merge_lines")

    @pytest.mark.parametrize(
        ("body", "entries", "prose"),
        [
            (
                f"{NAGY}.............",
                [("Nagy_2017_x.R", NAGY.split(" ", 1)[1])],
                [],
            ),
            (
                "`P_1998_p.R` (effect on Ka: `ka <- exp(lka + e * X)` (29% lower; Table 4)."
                " The CL effect (oral only (paper p. 3)......................",
                [("P_1998_p.R", "(effect on Ka: `ka <- exp(lka + e * X)` (29% lower; Table 4)")],
                ["The CL effect (oral only (paper p. 3)"],
            ),
            (
                "`A.R` (a), `B.R`, `C.R` (c (nested) note). Prose after the list.",
                [("A.R", "(a)"), ("B.R", ""), ("C.R", "(c (nested) note)")],
                ["Prose after the list"],
            ),
            ("`A.R` (a)", [("A.R", "(a)")], []),
            ("`A.R` (a (b] c)..., `B.R` (b).", [("A.R", "(a (b] c)"), ("B.R", "(b)")], []),
            (
                "`A.R` -- a note. Closing remark; `B.R` -- b; see Notes.",
                [("A.R", "-- a note"), ("B.R", "-- b")],
                ["Closing remark", "see Notes"],
            ),
        ],
        ids=[
            "unclosed-then-stops",
            "unclosed-never-closed",
            "prose-after",
            "no-final-stop",
            "interval",
            "sentences",
        ],
    )
    def test_an_entry_ends_where_its_note_does(
        self, body: str, entries: list[tuple[str, str]], prose: list[str]
    ) -> None:
        """The union reads entries with the dedup's parser. An entry is its
        filename and note, up to the next entry, a ``;`` or a full stop that
        ends a sentence, wherever it stands: a closing remark belongs to the
        field. The full stops that end the field are no entry's, so their
        run never grows."""
        dd = load_helper("dedup_canonical_headers")
        examples = dd._examples(dd._Field("Example models", [f"- **Example models:** {body}"]))
        assert [(e.model, e.note) for e in examples.entries] == entries
        assert examples.prose == prose

    def test_a_run_with_nothing_to_add_changes_no_byte(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The merged branch touched the file, so every line went through the emitter."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: TRICKY_REGISTER})
        push_task_branch(
            repo,
            "claude/age",
            {REGISTER: TRICKY_REGISTER + "\n### AGE (**canonical for age**)\n"},
            "Register AGE",
        )
        wt = consolidate(repo, ["origin/claude/age"], CONSOLIDATION)
        before = (wt / REGISTER).read_bytes()
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert (proc.returncode, proc.stdout) == (0, "")
        assert proc.stderr.endswith(f"# nothing to add; left unchanged: {wt / REGISTER}\n")
        assert (wt / REGISTER).read_bytes() == before

    def test_running_twice_is_running_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two branches add to the line with the unclosed annotation; -X theirs keeps one."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: TRICKY_REGISTER})
        dots = f"{NAGY}............."
        for name, entry in (("p", "`P_2020_p.R` (p)"), ("q", "`Q_2021_q.R` (q)")):
            text = TRICKY_REGISTER.replace(dots, f"{dots}, {entry}")
            push_task_branch(repo, f"claude/{name}", {REGISTER: text}, f"Add {name}")
        wt = consolidate(repo, ["origin/claude/p", "origin/claude/q"], CONSOLIDATION)
        assert "P_2020_p.R" not in (wt / REGISTER).read_text(), "the fixture lost nothing"

        first = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert first.returncode == 0, first.stderr
        once = (wt / REGISTER).read_bytes()
        assert once.decode() == TRICKY_REGISTER.replace(
            dots, f"{dots}, `Q_2021_q.R` (q), `P_2020_p.R` (p)"
        )
        second = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert second.returncode == 0, second.stderr
        assert second.stderr.endswith(f"# nothing to add; left unchanged: {wt / REGISTER}\n")
        assert (wt / REGISTER).read_bytes() == once


class TestUnionEditsFieldsInPlace:
    """The union reads each Example-models field whole, with the dedup's
    parser, and edits it where it stands: prose before, between and after
    the entries stays where it is, an added entry takes none of the last
    entry's words, and a model listed twice stays listed twice."""

    HEAD = "## Body size\n\n### WT (**canonical for weight**)\n\n"

    def _merge(self, base: str, *branches: str, current: str | None = None) -> Any:
        """What emit_merged makes of ``current`` (the base by default), with
        each branch cut from the base."""
        u = load_helper("union_merge_lines")
        base_text = self.HEAD + base
        fork = u.entry_map(base_text)
        union = u.collect_entries(base_text, [(self.HEAD + b, fork) for b in branches])
        return u.emit_merged(self.HEAD + (base if current is None else current), union)

    @pytest.mark.parametrize(
        ("base", "branch", "result"),
        [
            (
                "- **Example models:** Fits: `A.R` for the base case; `B.R` for the chain case.\n",
                "- **Example models:** Fits: `A.R` for the base case; `B.R` for the chain case,"
                " `C.R` (new).\n",
                "- **Example models:** Fits: `A.R` for the base case; `B.R` for the chain case,"
                " `C.R` (new).\n",
            ),
            (
                "- **Example models:** `A.R` (a). Set to 0 to simulate the drug effect only.\n",
                "- **Example models:** `A.R` (a), `B.R` (b). Set to 0 to simulate the drug effect"
                " only.\n",
                "- **Example models:** `A.R` (a), `B.R` (b). Set to 0 to simulate the drug effect"
                " only.\n",
            ),
            (
                "- **Example models:** `A.R` (first), `A.R` (second, longer).\n",
                "- **Example models:** `A.R` (first), `A.R` (second, longer), `B.R` (b).\n",
                "- **Example models:** `A.R` (first), `A.R` (second, longer), `B.R` (b).\n",
            ),
            (
                "- **Example models:**\n  - `A.R` -- a.\n",
                "- **Example models:**\n  - `A.R` -- a.\n  - `B.R` -- b.\n",
                "- **Example models:**\n  - `A.R` -- a.\n  - `B.R` -- b\n",
            ),
            (
                "- **Example models:** `A.R` (a),\n  `B.R` (b).\n",
                "- **Example models:** `A.R` (a),\n  `B.R` (b), `C.R` (c).\n",
                "- **Example models:** `A.R` (a),\n  `B.R` (b), `C.R` (c).\n",
            ),
        ],
        ids=["prose-around-entries", "closing-remark", "listed-twice", "sub-bullets", "wrapped"],
    )
    def test_a_lost_entry_comes_back_and_nothing_else_moves(
        self, base: str, branch: str, result: str
    ) -> None:
        emitted = self._merge(base, branch)
        assert (emitted.text, emitted.hand) == (self.HEAD + result, [])

    def _thrice(self, base: str, branches: list[str], current: str) -> Any:
        """emit_merged run once, and checked against twice and three times."""
        u = load_helper("union_merge_lines")
        base_text = self.HEAD + base
        fork = u.entry_map(base_text)
        union = u.collect_entries(base_text, [(self.HEAD + b, fork) for b in branches])
        once = u.emit_merged(self.HEAD + current, union)
        twice = u.emit_merged(once.text, union)
        thrice = u.emit_merged(twice.text, union)
        assert once.text == twice.text == thrice.text
        return once

    def test_a_closing_remark_after_a_run_on_note_stays(self) -> None:
        """The remark belongs to the field, not to B's note: a branch that put
        C after B neither shortened B's note nor took the remark away."""
        base = (
            "- **Example models:** `A_2020_a.R` (a), `B_2021_b.R` -- b-note."
            " Closing remark about all of them.\n"
        )
        branch = base.replace("b-note.", "b-note, `C_2022_c.R` (c).")
        emitted = self._thrice(base, [branch], base)
        assert emitted.text == self.HEAD + branch
        assert emitted.hand == []

    @pytest.mark.parametrize(
        ("base", "branch", "result"),
        [
            (
                "- **Example models:** `A.R` (note). Closing remark.\n",
                "- **Example models:**\n  - `A.R` (note). Extra sentence.\n",
                "- **Example models:** `A.R` (note). Closing remark.\n",
            ),
            (
                "- **Example models:** `A.R` (a). Closing remark.\n",
                "- **Example models:** `A.R` (a) (more words). Closing remark.\n",
                "- **Example models:** `A.R` (a) (more words). Closing remark.\n",
            ),
            (
                "- **Example models:** `A.R` (a), `B.R` (b). Closing remark.\n",
                "- **Example models:** `A.R` (a), `B.R` (b) -- extra words. Closing remark.\n",
                "- **Example models:** `A.R` (a), `B.R` (b) -- extra words. Closing remark.\n",
            ),
            (
                "- **Example models:** `A.R` (a).\n",
                "- **Example models:** `A.R` (a).\n  - `N.R` -- why it is here\n",
                "- **Example models:** `A.R` (a), `N.R` (why it is here).\n",
            ),
        ],
        ids=["bullet-sentence", "longer-note", "run-on-note", "bullet-form"],
    )
    def test_running_twice_or_three_times_is_running_once(
        self, base: str, branch: str, result: str
    ) -> None:
        """A note is compared by what it says, inline or in a sub-bullet, and a
        closing remark is no note's: nothing grows, doubles or flips form.
        Prose a branch added that the field lacks goes to the report."""
        emitted = self._thrice(base, [branch], base)
        assert emitted.text == self.HEAD + result
        set_aside = [d.dropped for h in emitted.hand for d in h.differences]
        assert set_aside == ([["Extra sentence"]] if "Extra" in branch else [])

    def test_two_copies_of_a_block_trade_entries_and_keep_one_closing_remark(self) -> None:
        """FVIII_BL on 2026-10-23: two branches registered it, one inline with a
        closing remark, one with sub-bullets, and both copies survived the
        merge. Each copy gains the other's models; the remark stays once."""
        u = load_helper("union_merge_lines")
        head = "## Coagulation\n\n### FVIII_BL (**canonical for baseline FVIII**)\n"
        inline = (
            head + "- **Example models:** `deJager_2020_factorviii.R` (observation"
            " `Cc = central / vc + FVIII_BL`; Supplement 1 Eq. 2). Set to 0 to simulate the"
            " drug-attributable FVIII only.\n"
        )
        listed = (
            head + "- **Example models:**\n  - `Bukkems_2022_factorviii.R` (observation; Eq. 2)."
            " `Bukkems_2022_factorviii_thrombinPeak.R` also drives its Emax with it.\n"
        )
        base = "## Coagulation\n\n### PLT (**canonical for platelets**)\n- **Units:** 1/nL\n"
        union = u.collect_entries(
            base, [(base + inline, u.entry_map(base)), (base + listed, u.entry_map(base))]
        )
        current = base + inline + "\n" + listed
        once = u.emit_merged(current, union)
        assert u.emit_merged(u.emit_merged(once.text, union).text, union).text == once.text
        assert once.text == (
            base
            + inline.replace(
                "Eq. 2). Set",
                "Eq. 2), `Bukkems_2022_factorviii.R` (observation; Eq. 2),"
                " `Bukkems_2022_factorviii_thrombinPeak.R` also drives its Emax with it. Set",
            )
            + "\n"
            + listed
            + "  - `deJager_2020_factorviii.R` (observation `Cc = central / vc + FVIII_BL`;"
            " Supplement 1 Eq. 2)\n"
        )
        assert once.text.count("Set to 0 to simulate") == 1
        assert once.hand == []

    def test_a_branch_model_for_a_field_that_lists_none_goes_to_the_report(self) -> None:
        base = "- **Example models:** none yet.\n"
        branch = "- **Example models:** `N.R` (n).\n"
        emitted = self._thrice(base, [branch], base)
        assert emitted.text == self.HEAD + base
        assert [(d.what, d.dropped) for h in emitted.hand for d in h.differences] == [
            ("Example models entry for N.R", ["`N.R` (n)"])
        ]

    def test_a_note_held_only_inside_a_longer_word_is_reported(self) -> None:
        """Two branches annotate N differently. The longer note holds the
        shorter one only inside a longer number ("120" in "1200"), so the
        shorter says something the kept one does not and goes to the report."""
        base = "- **Example models:** `A.R` (a).\n"
        longer = base.replace("(a).", "(a), `N.R` (CrCL capped at 1200).")
        shorter = base.replace("(a).", "(a), `N.R` (CrCL capped at 120).")
        emitted = self._thrice(base, [longer, shorter], shorter)
        assert emitted.text == self.HEAD + longer
        assert [(d.what, d.dropped) for h in emitted.hand for d in h.differences] == [
            ("Example models entry for N.R", ["`N.R` (CrCL capped at 120)"])
        ]

    def test_a_corrected_note_in_a_wrapped_field_keeps_the_line_breaks(self) -> None:
        base = "- **Example models:** `A.R` (a: 12 mg),\n  `B.R` (b).\n"
        corrected = base.replace("12 mg", "21 mg")
        assert self._thrice(base, [corrected], base).text == self.HEAD + corrected

    def test_a_change_of_form_alone_is_no_correction(self) -> None:
        """claude/move only moves A to a sub-bullet; claude/fix corrects its dose.
        The correction is the one that counts, and nothing is reported."""
        base = "- **Example models:** `A.R` (a: 12 mg), `C.R` (c).\n"
        moved = "- **Example models:** `C.R` (c).\n  - `A.R` -- a: 12 mg\n"
        fixed = base.replace("12 mg", "21 mg")
        emitted = self._thrice(base, [moved, fixed], base)
        assert emitted.text == self.HEAD + fixed
        assert not any("correct" in note for note in emitted.notes)

    def test_prose_a_branch_repeats_is_counted(self) -> None:
        """claude/b's new entry ends with the sentence A's has; the result holds
        it once, the branch twice, so the second is reported."""
        base = "- **Example models:** `A.R` (a). See Notes.\n"
        branch = base + "  - `B.R` (b). See Notes.\n"
        emitted = self._thrice(base, [branch], base)
        assert (
            emitted.text == self.HEAD + "- **Example models:** `A.R` (a), `B.R` (b). See Notes.\n"
        )
        assert [d.dropped for h in emitted.hand for d in h.differences] == [["See Notes"]]

    def test_prose_after_a_removed_entry_stays(self) -> None:
        """It is the field's, not the removed entry's."""
        base = "- **Example models:** `Old.R` (old); see the table, `C.R` (c).\n"
        removed = "- **Example models:** see the table, `C.R` (c).\n"
        emitted = self._thrice(base, [removed], base)
        assert emitted.text == self.HEAD + removed

    def test_a_field_whose_own_entries_all_went_takes_the_others(self) -> None:
        """The merged copy lists only Old, which a branch removed; K, which the
        base has, comes back with no ", " left before it."""
        base = "- **Example models:** `Old.R` (old), `K.R` (k).\n"
        removed = "- **Example models:** `K.R` (k).\n"
        stale = "- **Example models:** `Old.R` (old).\n"
        emitted = self._merge(base, removed, current=stale)
        assert emitted.text == self.HEAD + removed

    def test_a_removed_entry_takes_only_its_own_text(self) -> None:
        line = "- **Example models:** `A.R` (a), `Old.R` (old), `C.R` (c). Closing remark.\n"
        base = line.replace(", `C.R` (c)", "")
        removed = base.replace(", `Old.R` (old)", "")
        emitted = self._merge(base, removed, line, current=line)
        assert emitted.text == self.HEAD + line.replace("`Old.R` (old), ", "")
        assert (
            emitted.notes[-1]
            == "# dropped 1 entry a merged branch removed: Body size / WT (**canonical for weight**) / Old.R"
        )

    def test_every_note_longest_wins_sets_aside_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two branches add one model to one line in different words; -X theirs
        keeps the second. The union keeps the longer note and sends the other,
        verbatim, to the hand-union report it shares with the dedup."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER})
        for name, note in (("long", "(a longer note on N)"), ("short", "(short)")):
            text = _with_models(f"`N_2020_n.R` {note}")
            push_task_branch(repo, f"claude/{name}", {REGISTER: text}, f"Add N ({name})")
        wt = consolidate(repo, ["origin/claude/long", "origin/claude/short"], CONSOLIDATION)
        report = tmp_path / "hand-union.md"
        report.write_text("# Hand union needed in the union file\n")
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo), "--report", report)
        assert proc.returncode == 0, proc.stderr
        assert (wt / REGISTER).read_text() == _with_models("`N_2020_n.R` (a longer note on N)")
        assert report.read_text() == (
            "# Hand union needed in the union file\n"
            f"# Hand union needed in {REGISTER}\n"
            "\n"
            "Two merged copies of the register annotate each model below differently.\n"
            "The union kept the longer annotation, or a branch's correction; the other\n"
            "is below, verbatim. Union it into the register by hand, keeping each\n"
            "source's attribution, and commit.\n"
            "\n"
            "## Body size / WT (**canonical for body weight**)\n"
            "\n"
            "### Example models entry for N_2020_n.R\n"
            "\n"
            "In the register:\n"
            "\n"
            "````\n"
            "`N_2020_n.R` (a longer note on N)\n"
            "````\n"
            "\n"
            "In a merged copy:\n"
            "\n"
            "````\n"
            "`N_2020_n.R` (short)\n"
            "````\n"
            "\n"
        )


class TestABacktickedHeadingIsNotTheBareName:
    """nlmixr2lib's register parsers keep a heading's backticks:
    checkNamingRegisters.R reads ``### `prob` `` as a pseudo entry (a pattern
    or a note, which registers no canonical) and conventions.R drops the name
    as no identifier. So ``### `prob` `` and ``### prob`` are two headings,
    to the dedup, the restore and the placement check alike."""

    BLOCK = "\n### {heading} (**{what}**)\n\n- **Example models:** `{model}` ({what}).\n"

    @pytest.mark.parametrize(
        ("on_base", "added"),
        [("prob", "`prob`"), ("`prob`", "prob")],
        ids=["adds-backticked", "adds-bare"],
    )
    def test_each_is_its_own_heading(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_base: str, added: str
    ) -> None:
        base = BASE_REGISTER + self.BLOCK.format(
            heading=on_base, what="on the base", model="Base_2019_b.R"
        )
        new_block = self.BLOCK.format(heading=added, what="added", model="Added_2020_a.R")
        both = base + new_block

        register = tmp_path / "register.md"
        register.write_text(both)
        proc = run_helper("dedup_canonical_headers.py", "--check", register)
        assert (proc.returncode, proc.stderr) == (
            0,
            f"# clean (no per-##-section duplicate canonicals): {register}\n",
        )

        placement = load_helper("verify_register_placement")
        assert dict(placement.parse(both)) == {
            "WT": {"Base_2000_x.R"},
            on_base: {"Base_2019_b.R"},
            added: {"Added_2020_a.R"},
        }

        zap = base + "\n### ZAP (**canonical for zap**)\n"
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: base})
        push_task_branch(repo, "claude/adds", {REGISTER: both}, "Add the added heading")
        push_task_branch(repo, "claude/zap", {REGISTER: zap}, "Register ZAP")
        wt = consolidate(repo, ["origin/claude/adds", "origin/claude/zap"], CONSOLIDATION)
        assert (wt / REGISTER).read_text() == zap, "the fixture lost nothing"
        proc = run_helper("restore_dropped_sections.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert f"    {added}  (## Body size)\n" in proc.stdout
        assert (wt / REGISTER).read_text() == zap + new_block


class TestABlockRunsToTheNextSectionOrEntry:
    """A ``### `` entry runs to the next ``##`` or ``###`` heading, as
    nlmixr2lib's register parsers read it: a ``####`` subsection and a ``# ``
    line inside it are part of it, for the dedup, the union and the restore."""

    DEEP = (
        "### DEEP (**canonical for deep**)\n\n#### Detail\n\nMore on deep.\n\n"
        "# An aside, still deep's\n\n- **Example models:** {models}.\n"
    )

    def test_the_dedup_collapses_the_whole_block(self, tmp_path: Path) -> None:
        register = tmp_path / "register.md"
        register.write_text(
            "## S\n\n"
            + self.DEEP.format(models="`A_2020_a.R` (a)")
            + "\n"
            + self.DEEP.format(models="`A_2020_a.R` (a), `B_2021_b.R` (b)")
        )
        proc = run_helper("dedup_canonical_headers.py", register)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert register.read_text() == "## S\n\n" + self.DEEP.format(
            models="`A_2020_a.R` (a), `B_2021_b.R` (b)"
        )

    def test_the_union_reads_a_field_after_a_subsection(self) -> None:
        u = load_helper("union_merge_lines")
        base = "## S\n\n" + self.DEEP.format(models="`A_2020_a.R` (a)")
        branch = "## S\n\n" + self.DEEP.format(models="`A_2020_a.R` (a), `N_2021_n.R` (n)")
        headings = u.headings_of(base)
        union = u.collect_entries(base, [(branch, u.entry_map(base, headings))], headings)
        assert u.emit_merged(base, union).text == branch

    def test_the_union_keeps_each_blocks_subsection_its_own(self) -> None:
        """Two entries, each with a ``#### Detail``: a model a branch adds to one
        is filed there once, and the other's field is left as it is."""
        u = load_helper("union_merge_lines")
        block = "### {name} (**c**)\n\n#### Detail\n\nText.\n\n- **Example models:** {models}.\n\n"
        base = "## S\n\n" + block.format(name="ONE", models="`A.R` (a)")
        base += block.format(name="TWO", models="`B.R` (b)")
        branch = base.replace("`A.R` (a).", "`A.R` (a), `N.R` (n).")
        headings = u.headings_of(base)
        union = u.collect_entries(base, [(branch, u.entry_map(base, headings))], headings)
        assert u.emit_merged(base, union).text == branch

    def test_the_restore_inserts_after_a_hash_line_in_the_section(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``# `` line in a section belongs to the entry above it, so a block
        restored into that section goes after it, at the section's end."""
        base = BASE_REGISTER + "\n# A note on WT\n\nStill WT's.\n"
        new_block = self.DEEP.format(models="`D_2020_d.R` (d)")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: base})
        push_task_branch(repo, "claude/adds", {REGISTER: base + "\n" + new_block}, "Add D")
        zap = base + "\n### ZAP (**canonical for zap**)\n"
        push_task_branch(repo, "claude/zap", {REGISTER: zap}, "Register ZAP")
        wt = consolidate(repo, ["origin/claude/adds", "origin/claude/zap"], CONSOLIDATION)
        assert (wt / REGISTER).read_text() == zap, "the fixture lost nothing"
        proc = run_helper("restore_dropped_sections.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (wt / REGISTER).read_text() == zap + "\n" + new_block

    def test_the_restore_puts_the_whole_block_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        deep = self.DEEP.format(models="`D_2020_d.R` (d)")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: BASE_REGISTER})
        push_task_branch(repo, "claude/adds", {REGISTER: BASE_REGISTER + "\n" + deep}, "Add D")
        zap = BASE_REGISTER + "\n### ZAP (**canonical for zap**)\n"
        push_task_branch(repo, "claude/zap", {REGISTER: zap}, "Register ZAP")
        wt = consolidate(repo, ["origin/claude/adds", "origin/claude/zap"], CONSOLIDATION)
        assert (wt / REGISTER).read_text() == zap, "the fixture lost nothing"
        proc = run_helper("restore_dropped_sections.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (wt / REGISTER).read_text() == zap + "\n" + deep


class TestUnionFindsAFieldUnderAnyOfItsHeadingsNames:
    """A field is the canonical's, whatever its heading says about it. When
    one branch adds a name to a heading, reorders its names or rewords its
    description, and that branch merges last, the merge keeps its heading
    over a field another branch added a model to; the union must still put
    that model back under the heading the merge kept."""

    TEXT = "# Covariates\n\n## Fractions\n\n### {heading}\n\n- **Example models:** {models}.\n"

    RESULT = "## F\n\n### fm_a (**a**)\n\n- **Example models:** `A.R`.\n\n### fm_b (**b**)\n"

    @pytest.mark.parametrize("heading", ["fm_a, fm_b (**ab**)", "fm_b, fm_a (**ab**)"])
    def test_a_heading_spanning_two_result_headings_takes_the_first_sorted(
        self, heading: str
    ) -> None:
        """A copy's heading that declares the names of two headings in the merge
        result stands for the one that sorts first, whatever order it lists
        them in, so every copy lands in the same bucket."""
        u = load_helper("union_merge_lines")
        branch = f"## F\n\n### {heading}\n\n- **Example models:** `A.R`, `N.R`.\n"
        buckets = {bucket for bucket, *_ in u._entries(branch, u.headings_of(self.RESULT))}
        assert buckets == {("F", "fm_a (**a**)")}

    def test_a_heading_resolves_within_its_own_section(self) -> None:
        """Two sections may each register a name: a copy's reworded heading
        under ``## G`` stands for G's heading, not F's, so its model is filed
        under G."""
        u = load_helper("union_merge_lines")
        f_block = "## F\n\n### fm_a (**a**)\n\n- **Example models:** `A.R`.\n"
        g_block = "\n## G\n\n### fm_a (**g**)\n\n- **Example models:** `G.R`{more}.\n"
        base = f_block + g_block.format(more="")
        branch = f_block + g_block.format(more=", `N.R`").replace("(**g**)", "(**g, reworded**)")
        headings = u.headings_of(base)
        union = u.collect_entries(base, [(branch, u.entry_map(base, headings))], headings)
        assert u.emit_merged(base, union).text == f_block + g_block.format(more=", `N.R`")

    @pytest.mark.parametrize(
        ("base_heading", "branch_heading"),
        [
            ("fm_a (**fraction a**)", "fm_a, fm_b (**fraction a**)"),
            ("fm_a, fm_b (**fractions**)", "fm_b, fm_a (**fractions**)"),
            ("fm_a (**fraction a**)", "fm_a (**fraction a, as the branch words it**)"),
        ],
        ids=["extended", "reordered", "reworded"],
    )
    def test_a_model_filed_under_the_old_heading_comes_back(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        base_heading: str,
        branch_heading: str,
    ) -> None:
        base = self.TEXT.format(heading=base_heading, models="`A_2020_a.R` (a)")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: base})
        added = self.TEXT.format(heading=base_heading, models="`A_2020_a.R` (a), `Y_2022_y.R` (y)")
        push_task_branch(repo, "claude/adds", {REGISTER: added}, "Add Y 2022")
        renamed = self.TEXT.format(
            heading=branch_heading, models="`A_2020_a.R` (a), `X_2021_x.R` (x)"
        )
        push_task_branch(repo, "claude/heads", {REGISTER: renamed}, "Add X 2021")
        wt = consolidate(repo, ["origin/claude/adds", "origin/claude/heads"], CONSOLIDATION)
        assert (wt / REGISTER).read_text() == renamed, "the fixture lost nothing"
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stderr
        assert (wt / REGISTER).read_text() == self.TEXT.format(
            heading=branch_heading,
            models="`A_2020_a.R` (a), `X_2021_x.R` (x), `Y_2022_y.R` (y)",
        )


class TestUnionHonoursWhatABranchRemovedOrCorrected:
    """A branch's own diff can remove an entry (a rename, a re-filing) or
    correct an annotation, not only add. The union read only additions: the
    base's old entry came back beside the renamed one, and a same-length or
    shorter correction lost to the base's annotation under "longest wins, the
    base's on a tie". The NEWS union had the same blind spot for reworded
    bullets (seven duplicates on the 2026-10-10 nlmixr2lib merge)."""

    LINE = "- **Example models:** `A_2020_a.R` (a: 12 mg), `Old_2019_x.R` (old)."
    BASE = f"# Covariates\n\n## Body size\n\n### WT (**canonical for weight**)\n\n{LINE}\n"

    def _world(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_line: str
    ) -> tuple[Path, Path]:
        """claude/fix rewrites the line; claude/add appends to the same line, so
        -X theirs keeps add's copy and fix's change is lost from the merge."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: self.BASE})
        push_task_branch(
            repo,
            "claude/fix",
            {REGISTER: self.BASE.replace(self.LINE, fixed_line)},
            "Fix the entry",
        )
        added = self.BASE.replace(
            "`Old_2019_x.R` (old).", "`Old_2019_x.R` (old), `C_2021_c.R` (c)."
        )
        push_task_branch(repo, "claude/add", {REGISTER: added}, "Add C 2021")
        wt = consolidate(repo, ["origin/claude/fix", "origin/claude/add"], CONSOLIDATION)
        assert fixed_line not in (wt / REGISTER).read_text(), "the fixture lost nothing"
        return repo, wt

    def test_a_renamed_entry_does_not_come_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        renamed = self.LINE.replace("`Old_2019_x.R`", "`New_2019_x.R`")
        repo, wt = self._world(tmp_path, monkeypatch, renamed)
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stderr
        line = next(x for x in (wt / REGISTER).read_text().splitlines() if "Example models" in x)
        assert line == (
            "- **Example models:** `A_2020_a.R` (a: 12 mg), `New_2019_x.R` (old), `C_2021_c.R` (c)."
        )
        assert (
            "# dropped 1 entry a merged branch removed:"
            " Body size / WT (**canonical for weight**) / Old_2019_x.R"
        ) in proc.stderr

    def test_a_same_length_correction_wins_over_the_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        corrected = self.LINE.replace("(a: 12 mg)", "(a: 21 mg)")
        repo, wt = self._world(tmp_path, monkeypatch, corrected)
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stderr
        line = next(x for x in (wt / REGISTER).read_text().splitlines() if "Example models" in x)
        assert line == (
            "- **Example models:** `A_2020_a.R` (a: 21 mg), `Old_2019_x.R` (old), `C_2021_c.R` (c)."
        )

    def test_a_correction_to_an_annotation_main_also_changed_does_not_override_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The branch saw "12 mg"; main has since written "15 mg". The branch's
        "21 mg" corrects text the base no longer has, so the base's stands."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: self.BASE})
        push_task_branch(
            repo,
            "claude/fix",
            {REGISTER: self.BASE.replace("(a: 12 mg)", "(a: 21 mg)")},
            "Fix the entry",
        )
        update_main(repo, {REGISTER: self.BASE.replace("(a: 12 mg)", "(a: 15 mg)")}, "main fix")
        added = self.BASE.replace("(a: 12 mg)", "(a: 15 mg)").replace(
            "`Old_2019_x.R` (old).", "`Old_2019_x.R` (old), `C_2021_c.R` (c)."
        )
        push_task_branch(repo, "claude/add", {REGISTER: added}, "Add C 2021")
        wt = consolidate(repo, ["origin/claude/fix", "origin/claude/add"], CONSOLIDATION)
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stderr
        assert self._line(wt) == (
            "- **Example models:** `A_2020_a.R` (a: 15 mg), `Old_2019_x.R` (old), `C_2021_c.R` (c)."
        )

    @staticmethod
    def _line(wt: Path) -> str:
        return next(x for x in (wt / REGISTER).read_text().splitlines() if "Example models" in x)

    def _run(self, repo: Path) -> subprocess.CompletedProcess[str]:
        proc = run_helper("union_merge_lines.py", *_verifier_args(repo))
        assert proc.returncode == 0, proc.stderr
        return proc

    def test_a_rename_run_twice_is_run_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        renamed = self.LINE.replace("`Old_2019_x.R`", "`New_2019_x.R`")
        repo, wt = self._world(tmp_path, monkeypatch, renamed)
        self._run(repo)
        once = (wt / REGISTER).read_bytes()
        second = self._run(repo)
        assert second.stderr.endswith(f"# nothing to add; left unchanged: {wt / REGISTER}\n")
        assert (wt / REGISTER).read_bytes() == once

    def test_an_empty_correction_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A correction that removes the annotation is still a correction."""
        repo, wt = self._world(tmp_path, monkeypatch, self.LINE.replace(" (a: 12 mg)", ""))
        self._run(repo)
        assert self._line(wt) == (
            "- **Example models:** `A_2020_a.R`, `Old_2019_x.R` (old), `C_2021_c.R` (c)."
        )

    def test_a_removal_of_an_entry_main_also_changed_is_not_honoured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The branch removed Old as it saw it; main has re-annotated Old since."""
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: self.BASE})
        push_task_branch(
            repo, "claude/fix", {REGISTER: self.BASE.replace(", `Old_2019_x.R` (old)", "")}, "Drop"
        )
        main = self.BASE.replace("(old)", "(old, re-annotated)")
        update_main(repo, {REGISTER: main}, "main re-annotates Old")
        added = main.replace("(old, re-annotated).", "(old, re-annotated), `C_2021_c.R` (c).")
        push_task_branch(repo, "claude/add", {REGISTER: added}, "Add C 2021")
        wt = consolidate(repo, ["origin/claude/fix", "origin/claude/add"], CONSOLIDATION)
        proc = self._run(repo)
        assert "Old_2019_x.R` (old, re-annotated)" in self._line(wt)
        assert "dropped" not in proc.stderr

    def test_an_entry_one_branch_removed_and_another_added_stays(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """claude/early, cut before main had Old, adds it; claude/fix removes it."""
        start = self.BASE.replace(", `Old_2019_x.R` (old)", "")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: start})
        push_task_branch(
            repo,
            "claude/early",
            {REGISTER: start.replace("(a: 12 mg).", "(a: 12 mg), `Old_2019_x.R` (old).")},
            "Add Old",
        )
        update_main(repo, {REGISTER: self.BASE}, "main gains Old")
        push_task_branch(repo, "claude/fix", {REGISTER: start}, "Drop Old")
        wt = consolidate(repo, ["origin/claude/early", "origin/claude/fix"], CONSOLIDATION)
        self._run(repo)
        assert "`Old_2019_x.R` (old)" in self._line(wt)

    def test_two_branches_correcting_one_annotation_differently_keep_the_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: self.BASE})
        for name, dose in (("a", "21 mg"), ("b", "31 mg")):
            text = self.BASE.replace("(a: 12 mg)", f"(a: {dose})")
            push_task_branch(repo, f"claude/{name}", {REGISTER: text}, f"Fix {name}")
        wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], CONSOLIDATION)
        proc = self._run(repo)
        assert "(a: 21 mg)" in self._line(wt)
        assert "# two merged branches correct" in proc.stderr

    def test_a_renamed_heading_does_not_empty_its_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """claude/fix renames the heading right above the line, so its copy has
        no entries in the old bucket; that is not a removal of them."""
        base = self.BASE.replace("**)\n\n- **Example", "**)\n- **Example")
        renamed = base.replace("### WT (**canonical for weight**)", "### WT (**weight**)")
        added = base.replace("`Old_2019_x.R` (old).", "`Old_2019_x.R` (old), `C_2021_c.R` (c).")
        repo = new_repo(tmp_path, monkeypatch, {REGISTER: base})
        push_task_branch(repo, "claude/fix", {REGISTER: renamed}, "Rename the heading")
        push_task_branch(repo, "claude/add", {REGISTER: added}, "Add C 2021")
        wt = consolidate(repo, ["origin/claude/fix", "origin/claude/add"], CONSOLIDATION)
        assert "canonical for weight" in (wt / REGISTER).read_text(), "the fixture lost nothing"
        proc = self._run(repo)
        line = self._line(wt)
        assert "`A_2020_a.R`" in line and "`Old_2019_x.R`" in line
        assert "dropped" not in proc.stderr

    def test_a_line_whose_entries_all_went_is_left_alone(self) -> None:
        """Every entry removed would leave "- **Example models:** ."; the line is
        kept as it is and reported instead."""
        u = load_helper("union_merge_lines")
        bucket = ("Body size", "WT (**canonical for weight**)")
        union = u.Union()
        union.annotations[bucket] = {"A_2020_a.R": "(a)"}
        union.base_order[bucket] = ["A_2020_a.R"]
        union.removed[bucket] = {"A_2020_a.R"}
        text = "## Body size\n\n### WT (**canonical for weight**)\n\n- **Example models:** `A_2020_a.R` (a).\n"
        emitted = u.emit_merged(text, union)
        assert emitted.text == text
        assert any("every entry" in note for note in emitted.notes)


class TestDedupCanonicalHeaders:
    DUPLICATED = """\
# Compartments

## Drugs

### col (**canonical for colistin**)

- **Example models:** `A_2020_col.R`.

### col (**canonical for colistin**)

- **Example models:** `B_2021_col.R` (with a longer annotation).

## Metabolites

### col (**suffix for a colistin metabolite**)

- **Example models:** `C_2022_col.R`.
"""
    DEDUPED = """\
# Compartments

## Drugs

### col (**canonical for colistin**)

- **Example models:** `B_2021_col.R` (with a longer annotation), `A_2020_col.R`.

## Metabolites

### col (**suffix for a colistin metabolite**)

- **Example models:** `C_2022_col.R`.
"""

    def test_collapses_a_duplicate_within_a_section(self, tmp_path: Path) -> None:
        """The longest block is kept and gains the other's example model,
        which has no annotation, so it is carried as the bare filename.

        The ``col`` under Metabolites is legitimate reuse in another section
        and stays: that is the default, per-section scope.
        """
        register = tmp_path / "compartment-names.md"
        register.write_text(self.DUPLICATED)

        proc = run_helper("dedup_canonical_headers.py", "--check", register)
        assert (proc.returncode, proc.stdout) == (1, "")
        assert proc.stderr == (
            f"# DUPLICATE canonical headers (per-##-section) in {register}: 1\n"
            "#   [Drugs] col x2 (lines [5, 9])\n"
        )
        assert register.read_text() == self.DUPLICATED, "--check must not edit"

        proc = run_helper("dedup_canonical_headers.py", register)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert proc.stdout == (
            f"deduped 1 canonical name(s) in {register}:\n"
            "  col: 2 -> 1  (+examples ['A_2020_col.R'])\n"
        )
        assert register.read_text() == self.DEDUPED

        proc = run_helper("dedup_canonical_headers.py", "--check", register)
        assert (proc.returncode, proc.stdout) == (0, "")
        assert proc.stderr == f"# clean (no per-##-section duplicate canonicals): {register}\n"

    def test_global_scope_flags_reuse_across_sections(self, tmp_path: Path) -> None:
        """The covariate register's scope: one canonical, one block, file-wide."""
        register = tmp_path / "covariate-columns.md"
        register.write_text(self.DEDUPED)
        proc = run_helper("dedup_canonical_headers.py", "--global", "--check", register)
        assert (proc.returncode, proc.stdout) == (1, "")
        assert proc.stderr == (
            f"# DUPLICATE canonical headers (whole-file) in {register}: 1\n"
            "#   col x2 (lines [5, 11])\n"
        )

    MULTI_NAME = """\
# Parameters

## Fractions

### fm_a (**fraction metabolised to a**)

- **Example models:** `A_2020_a.R`.

### fm_b, fm_a (**fractions metabolised to b and a**)

- **Example models:** `B_2021_b.R`.

### alpha, beta (**a pair**)

- **Example models:** `C_2022_c.R`.

### beta, alpha (**a pair**)

- **Example models:** `D_2023_d.R`.

### Why kon is not canonical

### Why kel is not canonical
"""

    def test_headings_that_share_any_name_are_duplicates(self, tmp_path: Path) -> None:
        """A heading declares every name before its description, as
        nlmixr2lib's register parsers read it: ``### fm_a`` and
        ``### fm_b, fm_a`` both register fm_a, and ``### alpha, beta`` and
        ``### beta, alpha`` both register both names. Two prose headings that
        only begin with the same word register different things."""
        register = tmp_path / "parameter-names.md"
        register.write_text(self.MULTI_NAME)
        proc = run_helper("dedup_canonical_headers.py", "--check", register)
        assert (proc.returncode, proc.stdout) == (1, "")
        assert proc.stderr == (
            f"# DUPLICATE canonical headers (per-##-section) in {register}: 2\n"
            "#   [Fractions] alpha, beta x2 (lines [13, 17])\n"
            "#   [Fractions] fm_a x2 (lines [5, 9])\n"
        )
        # The headings differ, which no mechanical union can settle.
        proc = run_helper("dedup_canonical_headers.py", register)
        assert (proc.returncode, proc.stdout) == (3, "")
        assert proc.stderr == (
            f"# HAND UNION NEEDED in {register}: ### fm_a (lines [5, 9]): the copies differ"
            " in heading; left as they are, merge them by hand\n"
            f"# HAND UNION NEEDED in {register}: ### alpha, beta (lines [13, 17]): the copies"
            " differ in heading; left as they are, merge them by hand\n"
        )
        assert register.read_text() == self.MULTI_NAME

    def test_a_heading_that_shares_a_name_with_two_groups_joins_them(self) -> None:
        """``### x`` and ``### y`` share nothing, and ``### x, y`` shares a name
        with each: the three register one canonical, so they are one group."""
        dd = load_helper("dedup_canonical_headers")
        text = "## S\n\n### x (**1**)\n\n### y (**2**)\n\n### x, y (**3**)\n"
        assert dd.find_dups(text.split("\n")) == {("S", "x, y"): [2, 4, 6]}

    def test_global_scope_joins_headings_across_sections(self, tmp_path: Path) -> None:
        """With --global a name is one canonical file-wide, whichever heading
        and section declares it; per section, the two are apart."""
        register = tmp_path / "covariate-columns.md"
        register.write_text("## S\n\n### a (**x**)\n\n## T\n\n### b, a (**x**)\n")
        proc = run_helper("dedup_canonical_headers.py", "--global", "--check", register)
        assert (proc.returncode, proc.stdout) == (1, "")
        assert proc.stderr == (
            f"# DUPLICATE canonical headers (whole-file) in {register}: 1\n"
            "#   a x2 (lines [3, 7])\n"
        )
        proc = run_helper("dedup_canonical_headers.py", "--check", register)
        assert (proc.returncode, proc.stderr) == (
            0,
            f"# clean (no per-##-section duplicate canonicals): {register}\n",
        )

    @pytest.mark.parametrize("check", [True, False], ids=["--check", "fix"])
    def test_a_crash_exits_2_not_the_duplicates_verdict(self, check: bool, tmp_path: Path) -> None:
        """A register it cannot read (not UTF-8) is a crash, exit 2, which no
        caller can take for --check's exit 1, "duplicates remain"."""
        register = tmp_path / "register.md"
        register.write_bytes(b"## S\n\n### \xff (**x**)\n")
        proc = run_helper("dedup_canonical_headers.py", *(["--check"] if check else []), register)
        assert (proc.returncode, proc.stdout) == (2, "")
        assert "UnicodeDecodeError" in proc.stderr

    @pytest.mark.parametrize("check", [True, False], ids=["--check", "fix"])
    def test_a_missing_file_is_an_error_and_nothing_is_edited(
        self, check: bool, tmp_path: Path
    ) -> None:
        """--check used to skip it and exit 0: a merge gate passing on no file."""
        register = tmp_path / "register.md"
        register.write_text(self.DUPLICATED)
        missing = tmp_path / "no-such.md"
        flags = ["--check"] if check else []
        proc = run_helper("dedup_canonical_headers.py", *flags, register, missing)
        assert (proc.returncode, proc.stdout) == (2, "")
        assert proc.stderr == f"ERROR: (dedup) no such file: {missing}\n"
        assert register.read_text() == self.DUPLICATED


class TestDedupCarriesWhatOnlyTheDroppedCopyHas:
    """Known-answer fixtures: what a dropped duplicate carries into the kept
    one, in which form, and when the two copies need a person instead."""

    @staticmethod
    def _dedup(tmp_path: Path, text: str) -> tuple[subprocess.CompletedProcess[str], str]:
        register = tmp_path / "covariate-columns.md"
        register.write_text(text)
        proc = run_helper("dedup_canonical_headers.py", "--global", register)
        return proc, register.read_text()

    def test_an_inline_entry_keeps_its_own_annotation(self, tmp_path: Path) -> None:
        text = (
            "## Body size\n\n"
            "### WT (**canonical for weight**)\n"
            "- **Description:** Body weight.\n"
            "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n"
            "- **Example models:** `A_2020_a.R` (allometric on CL, `(WT/70)^0.75`), "
            "`B_2021_b.R` (on V).\n\n"
            "### WT (**canonical for weight**)\n"
            "- **Description:** Body weight.\n"
            "- **Example models:** `A_2020_a.R` (allometric on CL, `(WT/70)^0.75`), "
            "`C_2022_c.R` (power, `exp(0.5 * log(WT / 70))`), `D_2023_d.R`.\n"
        )
        proc, out = self._dedup(tmp_path, text)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert out == (
            "## Body size\n\n"
            "### WT (**canonical for weight**)\n"
            "- **Description:** Body weight.\n"
            "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n"
            "- **Example models:** `A_2020_a.R` (allometric on CL, `(WT/70)^0.75`), "
            "`B_2021_b.R` (on V), `C_2022_c.R` (power, `exp(0.5 * log(WT / 70))`), "
            "`D_2023_d.R`.\n"
        )
        assert "merge dedup" not in out

    def test_an_empty_list_style_line_gets_sub_bullets(self, tmp_path: Path) -> None:
        """The label alone, with nothing after it: entries go under it as
        sub-bullets, not after the label as ", `X.R`"."""
        text = (
            "### pk (**canonical for a PK compartment**)\n"
            "- **Role:** state\n"
            "- **Example models:**\n"
            "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n\n"
            "### pk (**canonical for a PK compartment**)\n"
            "- **Role:** state\n"
            "- **Example models:** `E_2024_e.R` (two-compartment).\n"
        )
        proc, out = self._dedup(tmp_path, text)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert out == (
            "### pk (**canonical for a PK compartment**)\n"
            "- **Role:** state\n"
            "- **Example models:**\n"
            "  - `E_2024_e.R` (two-compartment)\n"
            "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n"
        )

    def test_list_and_inline_forms_meet(self, tmp_path: Path) -> None:
        """A list-style keeper gains sub-bullets; an inline keeper gains a
        list entry as ``(text)``."""
        listed = (
            "### Z (**canonical for z**)\n"
            "- **Example models:**\n"
            "  - `A_2020_a.R` -- first, with a long description of the model.\n\n"
            "### Z (**canonical for z**)\n"
            "- **Example models:** `B_2021_b.R` (second).\n"
        )
        proc, out = self._dedup(tmp_path, listed)
        assert proc.returncode == 0
        assert out == (
            "### Z (**canonical for z**)\n"
            "- **Example models:**\n"
            "  - `A_2020_a.R` -- first, with a long description of the model.\n"
            "  - `B_2021_b.R` (second)\n"
        )

        inline = (
            "### Y (**canonical for y**)\n"
            "- **Example models:** `A_2020_a.R` (first, with a long description of the model).\n\n"
            "### Y (**canonical for y**)\n"
            "- **Example models:**\n"
            "  - `B_2021_b.R` -- second.\n"
        )
        proc, out = self._dedup(tmp_path, inline)
        assert proc.returncode == 0
        assert out == (
            "### Y (**canonical for y**)\n"
            "- **Example models:** `A_2020_a.R` (first, with a long description of the model), "
            "`B_2021_b.R` (second).\n"
        )

    def test_source_alias_sub_bullets_are_unioned(self, tmp_path: Path) -> None:
        text = (
            "### SEX (**canonical for sex**)\n"
            "- **Source aliases:**\n"
            "  - `GENDER` -- used in `A_2020_a.R`, which codes 1 = female and 0 = male.\n"
            "- **Example models:** `A_2020_a.R`.\n"
            "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n\n"
            "### SEX (**canonical for sex**)\n"
            "- **Source aliases:**\n"
            "  - `GENDER` -- used in `A_2020_a.R`, which codes 1 = female and 0 = male.\n"
            "  - `MALE` -- inverted; used in `B_2021_b.R`.\n"
            "- **Example models:** `B_2021_b.R`.\n"
        )
        proc, out = self._dedup(tmp_path, text)
        assert proc.returncode == 0
        assert proc.stdout.endswith(
            "  SEX: 2 -> 1  (+examples ['B_2021_b.R']; +1 source alias(es))\n"
        )
        assert out == (
            "### SEX (**canonical for sex**)\n"
            "- **Source aliases:**\n"
            "  - `GENDER` -- used in `A_2020_a.R`, which codes 1 = female and 0 = male.\n"
            "  - `MALE` -- inverted; used in `B_2021_b.R`.\n"
            "- **Example models:** `A_2020_a.R`, `B_2021_b.R`.\n"
            "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n"
        )

    @pytest.mark.parametrize(
        ("kept", "dropped", "fields"),
        [
            ("- **Notes:** First note, the longer one.", "- **Notes:** Other note.", "Notes"),
            ("- **Role:** state, the longer one.", "- **Role:** output", "Role"),
            ("- **Units:** kg, the longer one.", "", None),
        ],
        ids=["notes", "role", "keeper-only-field"],
    )
    def test_prose_that_differs_is_left_for_a_hand_union(
        self, tmp_path: Path, kept: str, dropped: str, fields: str | None
    ) -> None:
        """Nothing is discarded silently: a group whose dropped copy says
        something the keeper words differently is left whole, reported, and
        exit 3; the other group in the file is still collapsed. A field only
        the keeper has loses nothing, so that group collapses."""
        group = (
            "### Q (**canonical for q**)\n"
            f"{kept}\n"
            "- **Example models:** `A_2020_a.R`.\n\n"
            "### Q (**canonical for q**)\n"
            + (f"{dropped}\n" if dropped else "")
            + "- **Example models:** `B_2021_b.R`.\n\n"
        )
        other = (
            "### R (**canonical for r**)\n"
            "- **Example models:** `C_2022_c.R`.\n\n"
            "### R (**canonical for r**)\n"
            "- **Example models:** `D_2023_d.R`.\n"
        )
        proc, out = self._dedup(tmp_path, group + other)
        register = tmp_path / "covariate-columns.md"
        collapsed_other = (
            "### R (**canonical for r**)\n- **Example models:** `C_2022_c.R`, `D_2023_d.R`.\n"
        )
        if fields is None:
            assert (proc.returncode, proc.stderr) == (0, "")
            assert out == (
                "### Q (**canonical for q**)\n"
                f"{kept}\n"
                "- **Example models:** `A_2020_a.R`, `B_2021_b.R`.\n\n" + collapsed_other
            )
            return
        assert proc.returncode == 3
        assert proc.stderr == (
            f"# HAND UNION NEEDED in {register}: ### Q (lines [1, 5]): the copies differ in "
            f"{fields}; left as they are, merge them by hand\n"
        )
        assert out == group + collapsed_other
        check = run_helper("dedup_canonical_headers.py", "--global", "--check", register)
        assert check.returncode == 1

    def test_a_different_heading_is_two_meanings(self, tmp_path: Path) -> None:
        text = (
            "### col (**canonical for colistin**)\n"
            "- **Example models:** `A_2020_a.R`.\n\n"
            "### col (**canonical for colestipol**)\n"
            "- **Example models:** `B_2021_b.R`.\n"
        )
        proc, out = self._dedup(tmp_path, text)
        register = tmp_path / "covariate-columns.md"
        assert (proc.returncode, out) == (3, text)
        assert proc.stderr == (
            f"# HAND UNION NEEDED in {register}: ### col (lines [1, 4]): the copies differ in "
            "heading; left as they are, merge them by hand\n"
        )


HISTORY = Path(__file__).resolve().parent.parent / "fixtures" / "registers" / "dedup_history"
KEPT_NOTES = "- **Notes:** Only this copy has notes, which makes it the longest, the one kept.\n"


def _pair(kept: str, dropped: str) -> str:
    """Two copies of ``### Q``; the first, with KEPT_NOTES, is the longest."""
    head = "### Q (**canonical for q**)\n"
    return f"{head}{kept}{KEPT_NOTES}\n{head}{dropped}"


def _blocks(dd: ModuleType, text: str) -> dict[str, list[Any]]:
    """Every ``### NAME`` block of ``text``, parsed by the dedup itself, by its
    heading's first word, as :func:`_plain_blocks` keys it."""
    lines = text.split("\n")
    heads, bounds = dd._parse(lines)
    out: dict[str, list[Any]] = defaultdict(list)
    for i, _, _ in heads:
        out[lines[i].split()[1]].append(dd._parse_block(lines[i : dd._block_end(i, bounds)]))
    return out


def _entries(dd: ModuleType, block: Any) -> list[Any]:
    return [e for f in block.named("Example models") for e in dd._examples(f).entries]


SHAPES = HISTORY.parent / "dedup_shapes"
WORD = re.compile(r"[A-Za-z0-9_.\-]+")
UNCOUNTED = frozenset({"and", "or", "plus", "none"})
"""Words a dedup may drop: what joins two entries, and the "none" of a field that lists nothing."""
FIELD_LINE = re.compile(r"^- \*\*[^*]+:\*\*")


def _words(text: str) -> set[str]:
    return {w.strip(".-") for w in WORD.findall(text)} - {""}


def _plain_blocks(text: str) -> dict[str, list[str]]:
    """Each ``### NAME`` block's text, by NAME, split on headings alone: the
    oracle reads the register without the dedup's parser."""
    out: dict[str, list[str]] = defaultdict(list)
    name, lines = None, []
    for line in [*text.split("\n"), "# end"]:
        if line.startswith("#"):
            if name is not None:
                out[name].append("\n".join(lines))
            name, lines = (line.split()[1], [line]) if line.startswith("### ") else (None, [])
        elif name is not None:
            lines.append(line)
    return out


def _example_text(block: str) -> str:
    """The text of a block's Example-models fields, up to the next field."""
    out, inside = [], False
    for line in block.split("\n"):
        if FIELD_LINE.match(line):
            inside = line.startswith("- **Example models:**")
        if inside:
            out.append(line)
    return "\n".join(out)


class TestDedupKeepsEveryModelAndWord:
    """With ``--report``, as merge_branches.sh runs it, every group collapses.

    Every model a dropped copy lists as an Example-models entry is then an
    entry of the kept block; a mention inside another entry's annotation is
    no entry. Every word a dropped copy says is in the register or, verbatim,
    in the hand-union report, and the report repeats nothing the register
    already says.
    """

    @staticmethod
    def _dedup(
        tmp_path: Path, text: str, *scope: str
    ) -> tuple[subprocess.CompletedProcess[str], str, str]:
        register = tmp_path / "covariate-columns.md"
        report = tmp_path / "hand-union.md"
        register.write_text(text)
        proc = run_helper(
            "dedup_canonical_headers.py", *(scope or ("--global",)), "--report", report, register
        )
        return proc, register.read_text(), report.read_text() if report.exists() else ""

    @pytest.mark.parametrize(
        ("kept", "dropped", "result", "carried"),
        [
            (
                "`A_2020_a.R` (x).",
                " `A_2020_a.R` and `B_2021_b.R` (y).",
                "`A_2020_a.R` (x), `B_2021_b.R` (y).",
                ["B_2021_b.R"],
            ),
            (
                "`A_2020_a.R` (x).",
                " `A_2020_a.R` (x); `B_2021_b.R` (y).",
                "`A_2020_a.R` (x), `B_2021_b.R` (y).",
                ["B_2021_b.R"],
            ),
            (
                "`A_2020_a.R` (refits the `B_2021_b.R` data).",
                " `B_2021_b.R` (original).",
                "`A_2020_a.R` (refits the `B_2021_b.R` data), `B_2021_b.R` (original).",
                ["B_2021_b.R"],
            ),
            (
                "`A_2020_a.R` (x).",
                " `B_2021_b.R` (after `C_2022_c.R`).",
                "`A_2020_a.R` (x), `B_2021_b.R` (after `C_2022_c.R`).",
                ["B_2021_b.R"],
            ),
            (
                "`A_2020_a.R` (x).",
                "\n  * `B_2021_b.R` -- y.\n  * `C_2022_c.R`",
                "`A_2020_a.R` (x), `B_2021_b.R` (y), `C_2022_c.R`.",
                ["B_2021_b.R", "C_2022_c.R"],
            ),
        ],
        ids=["and", "semicolon", "keeper-mentions-it", "dropped-mentions-one", "star-bullets"],
    )
    def test_every_model_listed_as_an_entry_stays_an_entry(
        self, tmp_path: Path, kept: str, dropped: str, result: str, carried: list[str]
    ) -> None:
        """A model joined by ``and`` or ``;`` was read as part of the entry
        before it and lost; a model the keeper names only inside an
        annotation was read as one it already lists."""
        text = _pair(f"- **Example models:** {kept}\n", f"- **Example models:**{dropped}\n")
        proc, out, report = self._dedup(tmp_path, text)
        assert (proc.returncode, proc.stderr, report) == (0, "", "")
        assert out == f"### Q (**canonical for q**)\n- **Example models:** {result}\n{KEPT_NOTES}"
        assert proc.stdout.endswith(f"  Q: 2 -> 1  (+examples {carried})\n")

    @pytest.mark.parametrize(
        ("kept", "result"),
        [
            (
                "`A_2020_a.R` (founding example). Set to 0 to simulate the drug effect only.",
                "`A_2020_a.R` (founding example), `B_2021_b.R` (second). "
                "Set to 0 to simulate the drug effect only.",
            ),
            (
                "`A_2020_a.R` (x); see Notes.",
                "`A_2020_a.R` (x), `B_2021_b.R` (second); see Notes.",
            ),
            (
                "`A_2020_a.R` -- the founding example.",
                "`A_2020_a.R` -- the founding example, `B_2021_b.R` (second).",
            ),
            ("`A_2020_a.R`", "`A_2020_a.R`, `B_2021_b.R` (second)"),
        ],
        ids=["prose-after-a-full-stop", "prose-after-a-semicolon", "run-on-entry", "no-stop"],
    )
    def test_carried_entries_go_after_the_last_entry(
        self, tmp_path: Path, kept: str, result: str
    ) -> None:
        """Prose that closes the keeper's list stays last."""
        text = _pair(
            f"- **Example models:** {kept}\n", "- **Example models:** `B_2021_b.R` (second).\n"
        )
        proc, out, report = self._dedup(tmp_path, text)
        assert (proc.returncode, proc.stderr, report) == (0, "", "")
        assert out == f"### Q (**canonical for q**)\n- **Example models:** {result}\n{KEPT_NOTES}"

    def test_whitespace_tabs_and_carriage_returns_are_no_difference(self, tmp_path: Path) -> None:
        """A CRLF file also keeps CRLF on the lines the dedup writes."""
        text = _pair(
            "- **Description:** Body weight, in kg.\n- **Example models:** `A_2020_a.R` (x).\n",
            "- **Description:**\tBody  weight,\tin kg. \n- **Example models:** `B_2021_b.R`.\n",
        )
        register = tmp_path / "covariate-columns.md"
        report = tmp_path / "hand-union.md"
        register.write_bytes(text.replace("\n", "\r\n").encode())
        proc = run_helper("dedup_canonical_headers.py", "--global", "--report", report, register)
        assert (proc.returncode, proc.stderr, report.exists()) == (0, "", False)
        assert register.read_bytes().decode() == (
            "### Q (**canonical for q**)\r\n"
            "- **Description:** Body weight, in kg.\r\n"
            "- **Example models:** `A_2020_a.R` (x), `B_2021_b.R`.\r\n"
            f"{KEPT_NOTES.rstrip()}\r\n"
        )

    def test_dropping_the_last_block_keeps_the_final_line_break(self, tmp_path: Path) -> None:
        """With no blank line between the copies, the file still ends with a line break."""
        example = "- **Example models:** `A_2020_a.R`.\n"
        text = _pair(example, example).replace(f"{KEPT_NOTES}\n", KEPT_NOTES)
        proc, out, _ = self._dedup(tmp_path, text)
        assert proc.returncode == 0
        assert out == f"### Q (**canonical for q**)\n{example}{KEPT_NOTES}"

    @pytest.mark.parametrize(
        ("kept", "dropped", "result"),
        [
            (
                "- **Source aliases:** none.\n",
                "- **Source aliases:**\n  - `GENDER` -- 1 = female.\n",
                "- **Source aliases:**\n  - `GENDER` -- 1 = female.\n",
            ),
            (
                "- **Source aliases:**\n  - `GENDER` -- 1 = female.\n",
                "- **Source aliases:** None.\n",
                "- **Source aliases:**\n  - `GENDER` -- 1 = female.\n",
            ),
            (
                "- **Source aliases:** none.\n",
                "- **Source aliases:** none\n",
                "- **Source aliases:** none.\n",
            ),
        ],
        ids=["kept-none", "dropped-none", "both-none"],
    )
    def test_source_aliases_none_lists_nothing(
        self, tmp_path: Path, kept: str, dropped: str, result: str
    ) -> None:
        text = _pair(
            f"{kept}- **Example models:** `A_2020_a.R`.\n",
            f"{dropped}- **Example models:** `A_2020_a.R`.\n",
        )
        proc, out, report = self._dedup(tmp_path, text)
        assert (proc.returncode, proc.stderr, report) == (0, "", "")
        assert out == (
            f"### Q (**canonical for q**)\n{result}- **Example models:** `A_2020_a.R`.\n{KEPT_NOTES}"
        )

    def test_a_repeated_field_is_compared_as_written(self, tmp_path: Path) -> None:
        """Two identical copies that each repeat a field collapse; a repeat
        that differs is reported beside every field of that name."""
        block = (
            "### Q (**canonical for q**)\n"
            "- **Notes:** First.\n"
            "- **Example models:** `A_2020_a.R`.\n"
            "- **Notes:** Second, after the models.\n"
        )
        proc, out, report = self._dedup(tmp_path, f"{block}\n{block}")
        assert (proc.returncode, proc.stderr, report) == (0, "", "")
        assert out == block

        differing = block.replace("Second, after the models.", "Second, worded otherwise.")
        proc, out, report = self._dedup(tmp_path, f"{block}\n{differing}")
        assert proc.returncode == 0
        assert out == block
        assert (
            "### Notes\n\nIn the register:\n\n````\n"
            "- **Notes:** First.\n- **Notes:** Second, after the models.\n````\n\n"
            "In a dropped copy:\n\n````\n- **Notes:** Second, worded otherwise.\n````\n"
        ) in report

    def test_what_the_register_lacks_goes_to_the_report_verbatim(self, tmp_path: Path) -> None:
        """A different annotation for a model both copies list, prose in the
        dropped Example models, and a differing field: the register keeps its
        own wording and gains only the dropped copy's other entry."""
        text = _pair(
            "- **Description:** Q, as the copy kept describes it.\n"
            "- **Units:** kg\n- **Example models:** `A_2020_a.R` (terse).\n",
            "- **Units:** kilograms\n"
            "- **Example models:** Fits of 3-compartment extractions: "
            "`A_2020_a.R` (fitted Emax 1.2, Table 6); `B_2021_b.R` for the chain case.\n",
        )
        proc, out, report = self._dedup(tmp_path, text)
        register = tmp_path / "covariate-columns.md"
        assert proc.returncode == 0
        assert proc.stderr == (
            f"# HAND UNION NEEDED in {register}: ### Q: the copies differ in Units, "
            "Example models, Example models entry for A_2020_a.R; collapsed, the dropped "
            "wording is in "
            f"{tmp_path / 'hand-union.md'}\n"
        )
        assert out == (
            "### Q (**canonical for q**)\n"
            "- **Description:** Q, as the copy kept describes it.\n"
            "- **Units:** kg\n"
            "- **Example models:** `A_2020_a.R` (terse), `B_2021_b.R` for the chain case.\n"
            f"{KEPT_NOTES}"
        )
        assert report == (
            f"# Hand union needed in {register}\n"
            "\n"
            "Each canonical below was registered more than once. The register keeps\n"
            "one copy (the one the base has, else the longest); what a dropped copy\n"
            "said differently is below, verbatim. Union it into the register by hand,\n"
            "keeping each source's attribution, and commit.\n"
            "\n"
            "## Q (lines [1, 7] before the dedup)\n"
            "\n"
            "### Units\n"
            "\n"
            "In the register:\n"
            "\n"
            "````\n"
            "- **Units:** kg\n"
            "````\n"
            "\n"
            "In a dropped copy:\n"
            "\n"
            "````\n"
            "- **Units:** kilograms\n"
            "````\n"
            "\n"
            "### Example models\n"
            "\n"
            "In the register:\n"
            "\n"
            "````\n"
            "- **Example models:** `A_2020_a.R` (terse).\n"
            "````\n"
            "\n"
            "In a dropped copy:\n"
            "\n"
            "````\n"
            "Fits of 3-compartment extractions\n"
            "````\n"
            "\n"
            "### Example models entry for A_2020_a.R\n"
            "\n"
            "In the register:\n"
            "\n"
            "````\n"
            "`A_2020_a.R` (terse)\n"
            "````\n"
            "\n"
            "In a dropped copy:\n"
            "\n"
            "````\n"
            "`A_2020_a.R` (fitted Emax 1.2, Table 6)\n"
            "````\n"
            "\n"
        )
        check = run_helper("dedup_canonical_headers.py", "--global", "--check", register)
        assert check.returncode == 0

    @pytest.mark.parametrize(
        ("kept", "dropped", "result"),
        [
            (
                "- **Example models:** `A_2020_a.R` (a).\n",
                "- **Example models:** `B_2021_b.R` (b).\n  - `C_2022_c.R` -- under the list.\n",
                "- **Example models:** `A_2020_a.R` (a), `B_2021_b.R` (b),"
                " `C_2022_c.R` (under the list).\n",
            ),
            (
                "- **Example models:** `A_2020_a.R` (a).\n",
                "- **Example models:** `B_2021_b.R` (b),\n  `C_2022_c.R` (c).\n",
                "- **Example models:** `A_2020_a.R` (a), `B_2021_b.R` (b), `C_2022_c.R` (c).\n",
            ),
            (
                "- **Example models:** `A_2020_a.R` (a).\n",
                "- **Example models:**\n  `B_2021_b.R` is the chain case.\n",
                "- **Example models:** `A_2020_a.R` (a), `B_2021_b.R` is the chain case.\n",
            ),
            (
                "- **Example models:** `A_2020_a.R` (a).\n  * `C_2022_c.R` -- under the list.\n",
                "- **Example models:** `B_2021_b.R` (b).\n",
                "- **Example models:** `A_2020_a.R` (a).\n  * `C_2022_c.R` -- under the list.\n"
                "  * `B_2021_b.R` (b)\n",
            ),
            (
                "- **Example models:** `A_2020_a.R` (a),\n  `B_2021_b.R` (b).\n",
                "- **Example models:** `B_2021_b.R`, `C_2022_c.R` (c).\n",
                "- **Example models:** `A_2020_a.R` (a),\n  `B_2021_b.R` (b), `C_2022_c.R` (c).\n",
            ),
            (
                "- **Example models:**\n  * `A_2020_a.R` -- a.\n\n",
                "- **Example models:** `B_2021_b.R` (b).\n",
                "- **Example models:**\n  * `A_2020_a.R` -- a.\n  * `B_2021_b.R` (b)\n\n",
            ),
        ],
        ids=[
            "sub-bullet-under-inline",
            "wrapped",
            "label-then-text",
            "keeper-bullets-last",
            "keeper-wrapped",
            "bullets-then-blank",
        ],
    )
    def test_the_whole_field_is_read(
        self, tmp_path: Path, kept: str, dropped: str, result: str
    ) -> None:
        """The label line, the lines that continue it and the sub-bullets,
        under an inline list too: C_2022_c.R under the dropped copy's list is
        carried, and a wrapped keeper lists B_2021_b.R once and takes the new
        entry after its real last one."""
        proc, out, report = self._dedup(tmp_path, _pair(kept, dropped))
        assert (proc.returncode, proc.stderr, report) == (0, "", "")
        assert out == f"### Q (**canonical for q**)\n{result}{KEPT_NOTES}"

    def test_source_alias_text_outside_a_bullet_is_kept_or_reported(self, tmp_path: Path) -> None:
        """The keeper's text under its label stays when the dropped copy's
        bullets are added, and a dropped copy's text outside a bullet goes to
        the report."""
        kept = "- **Source aliases:**\n  Read from the dataset's own header.\n"
        dropped = "- **Source aliases:**\n  Named by the sponsor.\n  - `BW` -- weight.\n"
        proc, out, report = self._dedup(tmp_path, _pair(kept, dropped))
        assert proc.returncode == 0
        assert out == (
            "### Q (**canonical for q**)\n- **Source aliases:**\n"
            "  Read from the dataset's own header.\n  - `BW` -- weight.\n" + KEPT_NOTES
        )
        assert "In a dropped copy:\n\n````\n  Named by the sponsor.\n````\n" in report

    @pytest.mark.parametrize(
        ("body", "models"),
        [
            (f"{NAGY}............., `B_2021_b.R` (b).", ["Nagy_2017_x.R", "B_2021_b.R"]),
            ("`A.R` (a (b] c)..., `B.R` (b).", ["A.R", "B.R"]),
            ("`A.R` (unclosed note, `B.R` (b).", ["A.R", "B.R"]),
            ("`A.R` (+28.5% (4, 5], +33.3% (5, 6] h; `T_CONMED`), `B.R`.", ["A.R", "B.R"]),
            ("`A.R` (refits `B.R`; window (4, 5] h), `C.R`.", ["A.R", "C.R"]),
            ("`A.R` (uses `)` then `B.R` data), `C.R`.", ["A.R", "C.R"]),
            (
                "`P_1998_p.R` (effect on Ka: `ka <- exp(lka + e * X)` (29% lower; Table 4)."
                " The CL effect (oral only (paper p. 3)......................",
                ["P_1998_p.R"],
            ),
        ],
        ids=[
            "nagy",
            "interval-then-stops",
            "unclosed",
            "two-intervals",
            "mention",
            "paren-in-code",
            "never-closed",
        ],
    )
    def test_an_open_paren_hides_no_entry(self, body: str, models: list[str]) -> None:
        """A ``(`` nothing closes, and either bracket of a half-open interval,
        is text: the entries after it are entries, so a carried entry is not
        carried again by the next dedup."""
        dd = load_helper("dedup_canonical_headers")
        assert [e.model for e in dd._split_entries(body)[1]] == models

    def test_text_is_kept_only_as_whole_words(self, tmp_path: Path) -> None:
        """ "No" is not kept by "Nothing", "word" by "worde.g.", nor "12 mg" by
        "112 mg": a dropped copy's prose and notes compare on word boundaries,
        at both ends."""
        dd = load_helper("dedup_canonical_headers")
        assert (
            dd._within("No", "Nothing more"),
            dd._within("word", "worde.g. x"),
            dd._within("12 mg", "dosed at 112 mg"),
        ) == (False, False, False)
        assert dd._within("a  b", "x a b, y") is True
        kept = "- **Example models:** `A_2020_a.R` (a). Nothing more is known.\n"
        dropped = "- **Example models:** `A_2020_a.R` (a). No.\n"
        proc, _, report = self._dedup(tmp_path, _pair(kept, dropped))
        assert proc.returncode == 0
        assert "In a dropped copy:\n\n````\nNo\n````\n" in report

    @pytest.mark.parametrize(
        ("kept", "dropped", "reported"),
        [
            (
                "- **Example models:** `A_2020_a.R` (CrCL capped at 1200).\n",
                "- **Example models:** `A_2020_a.R` (CrCL capped at 120).\n",
                "`A_2020_a.R` (CrCL capped at 120)",
            ),
            (
                "- **Source aliases:**\n  Weights capped at 1200 kg.\n",
                "- **Source aliases:**\n  Weights capped at 120\n",
                "  Weights capped at 120",
            ),
        ],
        ids=["entry-note", "source-alias-text"],
    )
    def test_a_note_or_alias_text_is_kept_only_as_whole_words(
        self, tmp_path: Path, kept: str, dropped: str, reported: str
    ) -> None:
        """ "120" is not kept by "1200": a dropped copy's entry notes and
        source-alias text compare on word boundaries, as its prose does. The
        kept copy is written unchanged."""
        proc, out, report = self._dedup(tmp_path, _pair(kept, dropped))
        assert proc.returncode == 0
        assert out == f"### Q (**canonical for q**)\n{kept}{KEPT_NOTES}"
        assert f"In a dropped copy:\n\n````\n{reported}\n````\n" in report

    @pytest.mark.parametrize(
        ("kept", "result"),
        [
            (f"{NAGY}.............", f"{NAGY}, `B_2021_b.R` (b)............."),
            ("`A_2020_a.R` (unclosed note.", "`A_2020_a.R` (unclosed note, `B_2021_b.R` (b)."),
            (
                "`P_1998_p.R` (CL effect (oral only (paper p. 3)......",
                "`P_1998_p.R` (CL effect (oral only (paper p. 3), `B_2021_b.R` (b)......",
            ),
        ],
        ids=["nagy", "unclosed", "never-closed"],
    )
    def test_dedup_twice_is_dedup_once(self, tmp_path: Path, kept: str, result: str) -> None:
        """The entry carried after an open paren is an entry: a second copy
        listing it again carries nothing."""
        dropped = "- **Example models:** `B_2021_b.R` (b).\n"
        proc, once, _ = self._dedup(tmp_path, _pair(f"- **Example models:** {kept}\n", dropped))
        assert (proc.returncode, proc.stderr) == (0, "")
        assert once == f"### Q (**canonical for q**)\n- **Example models:** {result}\n{KEPT_NOTES}"
        again = once + "\n### Q (**canonical for q**)\n" + dropped
        proc, twice, report = self._dedup(tmp_path, again)
        assert (proc.returncode, proc.stderr, report, twice) == (0, "", "", once)
        assert proc.stdout.endswith("  Q: 2 -> 1\n")

    def test_the_copy_on_the_base_is_kept(self, tmp_path: Path) -> None:
        """With --prefer, the base's wording stays even when a branch's copy is
        longer; the branch's own words go to the report, so the merge reverts
        nothing of the base's."""
        base_copy = (
            "### Q (**canonical for q**)\n- **Notes:** As main words it.\n"
            "- **Example models:** `A_2020_a.R` (a).\n"
        )
        branch_copy = (
            "### Q (**canonical for q**)\n- **Notes:** As the branch words it, at more length.\n"
            "- **Example models:** `B_2021_b.R` (b).\n"
        )
        base = tmp_path / "base.md"
        base.write_text(base_copy)
        register = tmp_path / "covariate-columns.md"
        report = tmp_path / "hand-union.md"
        register.write_text(branch_copy + "\n" + base_copy)
        proc = run_helper(
            "dedup_canonical_headers.py", "--global", "--report", report, "--prefer", base, register
        )
        assert proc.returncode == 0, proc.stderr
        assert register.read_text() == base_copy.replace("(a).", "(a), `B_2021_b.R` (b).")
        assert "- **Notes:** As the branch words it, at more length.\n" in report.read_text()
        missing = tmp_path / "no-base.md"
        proc = run_helper("dedup_canonical_headers.py", "--prefer", missing, register)
        assert (proc.returncode, proc.stderr) == (2, f"ERROR: (dedup) no such file: {missing}\n")

    @pytest.mark.parametrize("fixture", sorted(HISTORY.glob("*.md")), ids=lambda p: p.stem)
    def test_real_duplicates_lose_no_model_and_no_word(self, fixture: Path, tmp_path: Path) -> None:
        """Every duplicate group a consolidation of nlmixr2lib met, as the
        register had it before the dedup ran (the commit is in the file name).

        Read without the dedup's parser: every word of every copy, and every
        backticked ``*.R`` of a copy's Example models, is in the kept block
        or the report. With it: every model a copy lists as an entry is an
        entry of the kept block. --check is clean.
        """
        dd = load_helper("dedup_canonical_headers")
        before = fixture.read_text()
        scope = () if "compartment-names" in fixture.name else ("--global",)
        proc, after, report = self._dedup(tmp_path, before, *scope)
        register = tmp_path / "covariate-columns.md"
        assert proc.returncode == 0, proc.stderr
        assert "merge dedup" not in after
        check = run_helper("dedup_canonical_headers.py", *scope, "--check", register)
        assert check.returncode == 0, check.stderr

        kept = _plain_blocks(after)
        for name, copies in _plain_blocks(before).items():
            assert (len(copies), len(kept[name])) == (2, 1), name
            result = kept[name][0]
            lost = {w for c in copies for w in _words(c)} - _words(result) - _words(report)
            assert lost - UNCOUNTED == set(), name
            kept_text = _example_text(result) + report
            for copy in copies:
                models = set(re.findall(r"`([A-Za-z0-9_.-]+\.R)`", _example_text(copy)))
                assert {m for m in models if f"`{m}`" not in kept_text} == set()
            listed = {e.model for c in _blocks(dd, before)[name] for e in _entries(dd, c)}
            assert listed <= {e.model for e in _entries(dd, _blocks(dd, after)[name][0])}

    @pytest.mark.parametrize(
        ("fixture", "name"),
        [
            (path, name)
            for path in sorted(SHAPES.glob("*.md"))
            for name in _plain_blocks(path.read_text())
        ],
        ids=lambda v: v.stem if isinstance(v, Path) else v,
    )
    def test_a_real_shape_dropped_loses_no_model_and_no_word(
        self, fixture: Path, name: str, tmp_path: Path
    ) -> None:
        """The 24 blocks of the 2026-10-23 nlmixr2lib registers with an
        Example-models field that has sub-bullets under an inline list, is
        wrapped over lines, or has a "(" that never closes: each is the dropped
        copy beside a longer one that lists a single other model."""
        dd = load_helper("dedup_canonical_headers")
        block = _plain_blocks(fixture.read_text())[name][0].rstrip("\n")
        keeper, skipping = [], False
        for line in block.split("\n"):
            if FIELD_LINE.match(line):
                skipping = line.startswith("- **Example models:**")
                if skipping:
                    line = "- **Example models:** `Zkeeper_2099_z.R` (the keeper's only model)."
                    keeper.append(line)
                    continue
            if not skipping:
                keeper.append(line)
        keeper.append("- **Notes:** " + "padding " * 400)
        scope = () if "compartment-names" in fixture.name else ("--global",)
        text = "## S\n\n" + "\n".join(keeper) + "\n\n" + block + "\n"
        proc, after, report = self._dedup(tmp_path, text, *scope)
        assert proc.returncode == 0, proc.stderr
        (result,) = _plain_blocks(after)[name]
        assert _words(block) - _words(result) - _words(report) - UNCOUNTED == set()
        models = set(re.findall(r"`([A-Za-z0-9_.-]+\.R)`", _example_text(block)))
        kept_text = _example_text(result) + report
        assert {m for m in models if f"`{m}`" not in kept_text} == set()
        dropped = _blocks(dd, "## S\n\n" + block)[name][0]
        kept = _blocks(dd, after)[name][0]
        assert {e.model for e in _entries(dd, dropped)} <= {e.model for e in _entries(dd, kept)}


GATE_PKG_VIGNETTE = """\
---
title: "gate"
---

```{r}
library(gatepkg)
stopifnot(gate_answer() == 42)
writeLines(c(normalizePath(find.package("gatepkg")), Sys.getenv("R_LIBS"),
             rxode2::getRxThreads(), data.table::getDTthreads(),
             paste(.libPaths(), collapse = .Platform$path.sep)), "RECORD")
plot(1:3)
```
"""


# A stand-in for nlmixr2lib's solve-failure gate (R/solveFailureGate.R).
# gate_solve() is a solve: with the gate installed, a failed one is recorded
# and stops, as the gate's exit hook on rxSolve() does; without it, it only
# stops.
SOLVE_STAND_IN = """\
.gateState <- new.env(parent = emptyenv())
.gateState$label <- NA_character_
.gateState$fired <- character()
gate_solve <- function(solves) {
  if (solves) return(data.frame(id = 1:3, cp = c(1, 2, 3)))
  if (is.na(.gateState$label)) stop("solve fails without a gate", call. = FALSE)
  msg <- sprintf("%s: rxSolve() could not solve 1 of 3 subject(s) (id=2)", .gateState$label)
  .gateState$fired <- c(.gateState$fired, msg)
  stop(msg, call. = FALSE)
}
"""
SOLVE_GATE_STAND_IN = """\
.installSolveFailureGate <- function(label) {
  .gateState$label <- label
  .gateState$fired <- character()
  invisible(NULL)
}
.solveFailureGateFired <- function() .gateState$fired
"""


def _article(name: str, code: str) -> str:
    return f'---\ntitle: "{name}"\n---\n\n```{{r}}\n{code}\n```\n'


# set.seed(1014L); runif(1), to 17 significant digits.
SEED_1014_RUNIF = "0.080750137567520142"
# seed.Rmd checks what pkgdown sets up before a render: the global environment,
# the seed, knitr.graphics.rel_path, and, where htmlwidgets is installed, the
# widget-id seed, which must leave the stream at seed 1014 as it found it.
GATE_ARTICLES = {
    "seed": _article(
        "seed",
        "stopifnot(identical(environment(), globalenv()))\n"
        f"stopifnot(abs(runif(1) - {SEED_1014_RUNIF}) < 1e-15)\n"
        "stopifnot(isFALSE(getOption('knitr.graphics.rel_path')))\n"
        "stopifnot(!requireNamespace('htmlwidgets', quietly = TRUE) ||\n"
        "  !is.null(get('.globals', envir = asNamespace('htmlwidgets'))$idSeed))",
    ),
    "solve_caught": _article(
        "solve_caught",
        "library(gatepkg)\nres <- try(gate_solve(FALSE), silent = TRUE)\n"
        'stopifnot(inherits(res, "try-error"))',
    ),
    "solve_uncaught": _article("solve_uncaught", "library(gatepkg)\ngate_solve(FALSE)"),
    "solve_ok": _article("solve_ok", "library(gatepkg)\nstopifnot(nrow(gate_solve(TRUE)) == 3L)"),
    "then_error": _article(
        "then_error",
        "library(gatepkg)\nres <- try(gate_solve(FALSE), silent = TRUE)\n"
        'stop("the article broke afterwards")',
    ),
}


class TestVerifyVignettesParallel:
    """The tests that render need nlmixr2lib and rxode2 installed: every
    worker loads them."""

    @pytest.fixture
    def rscript(self) -> str:
        rscript = shutil.which("Rscript")
        if rscript is None:
            pytest.skip("Rscript is not on PATH (CI installs no R), so the R script is not run")
        return rscript

    @pytest.fixture
    def rscript_with_callr(self, rscript: str) -> str:
        """Rscript, when it can load callr: the script loads callr before anything else."""
        probe = run(
            rscript,
            "-e",
            'quit(status = if (requireNamespace("callr", quietly = TRUE)) 0L else 1L)',
        )
        if probe.returncode != 0:
            pytest.skip("the R package callr is not installed, so the R script cannot start")
        return rscript

    def test_parses(self, rscript: str) -> None:
        proc = run(rscript, "-e", "invisible(parse(file = commandArgs(TRUE)[1]))", VIGNETTES_R)
        assert (proc.returncode, proc.stderr) == (0, "")

    @pytest.mark.parametrize("library", ["description-only", "full"])
    def test_renders_from_a_private_library_and_writes_nothing(
        self, rscript_with_callr: str, tmp_path: Path, library: str
    ) -> None:
        """The package is installed into the gate's own temporary library,
        never the user's, and the workers find it there through R_LIBS too.
        The worktree is read-only throughout: an install or a render that
        wrote into it would fail the vignette. Each worker runs rxode2 and
        data.table on 2 threads, as a 4-vCPU CI runner does.

        By default the workers see only a library linking what DESCRIPTION
        declares, the render harness and their dependencies, the private
        copy of the package included; with --full-lib they see the private
        library first, then the user's."""
        probe = run(
            rscript_with_callr,
            "-e",
            "ok <- all(vapply(c('nlmixr2lib', 'rxode2', 'rmarkdown'), requireNamespace,"
            " logical(1), quietly = TRUE)); quit(status = if (ok) 0L else 1L)",
        )
        if probe.returncode != 0:
            pytest.skip("nlmixr2lib, rxode2 or rmarkdown is not installed; the worker loads them")
        wt = tmp_path / "wt"
        record = tmp_path / "record.txt"
        files = {
            "DESCRIPTION": (
                "Package: gatepkg\nVersion: 0.0.1\nTitle: Gate\nDescription: Gate test.\n"
                "License: MIT\nAuthor: A\nMaintainer: A <a@example.org>\n"
                "Suggests: nlmixr2lib, rxode2, knitr, rmarkdown\n"
            ),
            "NAMESPACE": "export(gate_answer)\n",
            "R/answer.R": "gate_answer <- function() 42\n",
            "vignettes/articles/gate.Rmd": GATE_PKG_VIGNETTE.replace("RECORD", str(record)),
        }
        for rel, text in files.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(text)
        before = sorted(str(p.relative_to(wt)) for p in wt.rglob("*"))
        writable = [wt, *(p for p in wt.rglob("*") if p.is_dir())]
        for path in writable:
            path.chmod(0o555)
        try:
            proc = run(
                rscript_with_callr,
                VIGNETTES_R,
                "--worktree",
                wt,
                *(["--full-lib"] if library == "full" else []),
                "--jobs",
                "1",
                "--offline",
                "--results",
                tmp_path / "results.jsonl",
            )
        finally:
            for path in writable:
                path.chmod(0o755)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "SUMMARY: 1 ok / 0 failed / 1 total\n" in proc.stdout
        assert sorted(str(p.relative_to(wt)) for p in wt.rglob("*")) == before
        installed_at, r_libs, rx_threads, dt_threads, lib_paths = record.read_text().splitlines()
        assert (rx_threads, dt_threads) == ("2", "2")
        private = Path(installed_at).parent
        gate_dir = private.parent
        assert private.name == "lib" and gate_dir.name.startswith("vignette-gate-")
        first = gate_dir / ("desc-lib" if library == "description-only" else "lib")
        assert r_libs.split(os.pathsep)[0] == str(first)
        assert lib_paths.split(os.pathsep)[0] == str(first)
        user_lib = run(rscript_with_callr, "-e", "cat(.libPaths()[1])").stdout
        assert (user_lib in lib_paths.split(os.pathsep)) is (library == "full")
        if library == "description-only":
            assert "--- DESCRIPTION-only library path: " in proc.stdout
        assert not gate_dir.exists(), "the gate's temporary directory outlived the gate"
        user = run(rscript_with_callr, "-e", "cat(nzchar(system.file(package = 'gatepkg')))")
        assert user.stdout == "FALSE"

    def test_no_vignettes_is_a_clean_pass(self, rscript_with_callr: str, tmp_path: Path) -> None:
        """--skip-install keeps it off the network; no results file is written."""
        results = tmp_path / "results.jsonl"
        proc = run(
            rscript_with_callr,
            VIGNETTES_R,
            "--worktree",
            tmp_path,
            "--skip-install",
            "--results",
            results,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == (
            "--- no DESCRIPTION found; falling back to the full library path ---\n"
            "no vignettes found under vignettes/articles/; nothing to validate\n"
        )
        assert not results.exists()

    def test_only_rejects_names_it_cannot_find(
        self, rscript_with_callr: str, tmp_path: Path
    ) -> None:
        """A typo in --only must not look like a pass."""
        proc = run(
            rscript_with_callr,
            VIGNETTES_R,
            "--worktree",
            tmp_path,
            "--skip-install",
            "--results",
            tmp_path / "results.jsonl",
            "--only",
            "nope,Other.Rmd",
        )
        assert proc.returncode == 2, proc.stderr
        assert proc.stdout.endswith(
            "--only names 2 vignette(s) not present under vignettes/articles: nope, Other\n"
        )

    @pytest.fixture
    def rscript_with_render_stack(self, rscript_with_callr: str) -> str:
        """Rscript, when every worker can load nlmixr2lib, rxode2 and rmarkdown."""
        probe = run(
            rscript_with_callr,
            "-e",
            "ok <- all(vapply(c('nlmixr2lib', 'rxode2', 'rmarkdown'), requireNamespace,"
            " logical(1), quietly = TRUE)); quit(status = if (ok) 0L else 1L)",
        )
        if probe.returncode != 0:
            pytest.skip("nlmixr2lib, rxode2 or rmarkdown is not installed; the worker loads them")
        return rscript_with_callr

    @staticmethod
    def _results(path: Path) -> dict[str, tuple[bool, str]]:
        """(ok, message) per vignette file, from the gate's JSONL."""
        records = [json.loads(line) for line in path.read_text().splitlines()]
        return {r["file"]: (r["ok"], r["msg"]) for r in records}

    @pytest.mark.parametrize("gated", [True, False], ids=["gate", "no-gate"])
    def test_renders_as_cis_shard_does(
        self, rscript_with_render_stack: str, tmp_path: Path, gated: bool
    ) -> None:
        """A package with the solve-failure gate fails an article whose solve
        fired it, though the article caught the error, and leads the message
        of an article that then failed otherwise with the gate's, as CI's
        render shard does; one without the gate renders as before. Either
        way seed.Rmd finds pkgdown's render setup: the global environment,
        set.seed(1014), the widget-id seed (gatepkg suggests htmlwidgets, so
        the DESCRIPTION-only library links it) and knitr.graphics.rel_path."""
        wt = tmp_path / "wt"
        files = {
            "DESCRIPTION": (
                "Package: gatepkg\nVersion: 0.0.1\nTitle: Gate\nDescription: Gate test.\n"
                "License: MIT\nAuthor: A\nMaintainer: A <a@example.org>\n"
                "Suggests: nlmixr2lib, rxode2, knitr, rmarkdown, htmlwidgets\n"
            ),
            "NAMESPACE": "export(gate_solve)\n",
            "R/solve.R": SOLVE_STAND_IN + (SOLVE_GATE_STAND_IN if gated else ""),
            **{f"vignettes/articles/{name}.Rmd": text for name, text in GATE_ARTICLES.items()},
        }
        for rel, text in files.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(text)
        results = tmp_path / "results.jsonl"
        proc = run(
            rscript_with_render_stack,
            VIGNETTES_R,
            "--worktree",
            wt,
            "--jobs",
            "4",
            "--offline",
            "--results",
            results,
        )
        got = self._results(results)
        fired = "articles/{}: rxSolve() could not solve 1 of 3 subject(s) (id=2)"
        assert set(got) == {f"{name}.Rmd" for name in GATE_ARTICLES}, proc.stdout
        assert got["seed.Rmd"] == (True, ""), proc.stdout
        assert got["solve_ok.Rmd"] == (True, ""), proc.stdout
        assert proc.returncode == 1, proc.stdout + proc.stderr
        broke = "the article broke afterwards"
        if gated:
            assert got["solve_caught.Rmd"] == (False, fired.format("solve_caught"))
            # The render's error repeats the gate's message, so it is not
            # added after it; a different one is.
            assert got["solve_uncaught.Rmd"] == (False, fired.format("solve_uncaught"))
            assert got["then_error.Rmd"] == (False, fired.format("then_error") + "\n" + broke)
            assert "SUMMARY: 2 ok / 3 failed / 5 total\n" in proc.stdout
        else:
            assert got["solve_caught.Rmd"] == (True, "")
            assert got["solve_uncaught.Rmd"] == (False, "solve fails without a gate")
            assert got["then_error.Rmd"] == (False, broke)
            assert "SUMMARY: 3 ok / 2 failed / 5 total\n" in proc.stdout

    @staticmethod
    def _rxode2_here(rscript: str) -> tuple[str, str, str]:
        """Version, RemoteSha ("none" without one) and real path of the rxode2
        an Rscript loads by default."""
        proc = run(
            rscript,
            "-e",
            "p <- find.package('rxode2'); d <- read.dcf(file.path(p, 'DESCRIPTION'),"
            " fields = c('Version', 'RemoteSha')); cat(d[1, 1],"
            " if (is.na(d[1, 2])) 'none' else d[1, 2], normalizePath(p), sep = '\\n')",
        )
        version, sha, path = proc.stdout.splitlines()
        return version, sha, path

    def _plain_worktree(self, tmp_path: Path, chunk: str = "") -> Path:
        """A worktree without a DESCRIPTION holding one vignette, rendered
        with --skip-install against the library the workers find."""
        wt = tmp_path / "wt"
        (wt / "vignettes" / "articles").mkdir(parents=True)
        body = f"```{{r}}\n{chunk}\n```\n" if chunk else "Nothing to run.\n"
        (wt / "vignettes" / "articles" / "plain.Rmd").write_text(
            f'---\ntitle: "plain"\n---\n\n{body}'
        )
        return wt

    @pytest.mark.parametrize("same", [True, False], ids=["same-build", "other-build"])
    def test_reports_the_rxode2_build_against_cis(
        self, rscript_with_render_stack: str, tmp_path: Path, same: bool
    ) -> None:
        """The r-universe response comes from a file, so the test never
        reaches the network. A different RemoteSha is a WARNING, not a
        failure."""
        version, sha, path = self._rxode2_here(rscript_with_render_stack)
        if same and sha == "none":
            pytest.skip("the installed rxode2 records no RemoteSha, so no build can match it")
        ci_sha = sha if same else "0" * 40
        api = tmp_path / "rxode2.json"
        api.write_text(
            json.dumps(
                {
                    "Package": "rxode2",
                    "Version": "5.1.8.9000",
                    "RemoteSha": ci_sha,
                    "_created": "2026-12-03T18:30:16.000Z",
                }
            )
        )
        proc = run(
            rscript_with_render_stack,
            VIGNETTES_R,
            "--worktree",
            self._plain_worktree(tmp_path),
            "--skip-install",
            "--jobs",
            "1",
            "--rxode2-api",
            api,
            "--results",
            tmp_path / "results.jsonl",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = (
            f"--- rxode2 the workers load: {version}, RemoteSha {sha} ({path}) ---\n"
            f"--- rxode2 CI installs ({api}): 5.1.8.9000, RemoteSha {ci_sha}, built"
            " 2026-12-03T18:30:16.000Z ---\n"
        )
        warning = (
            f"WARNING: rxode2 here (RemoteSha {sha}) is not the r-universe build CI renders"
            f" with (RemoteSha {ci_sha}), so an article that renders here may still fail in"
            " CI. To render against CI's build, install it into a library of its own and run"
            " the gate again with --libs <that library>.\n"
        )
        assert report + ("" if same else warning) + "--- rendering 1 vignettes" in proc.stdout

    @pytest.mark.parametrize("how", ["offline", "unreadable"])
    def test_without_the_ci_build_the_gate_still_runs(
        self, rscript_with_render_stack: str, tmp_path: Path, how: str
    ) -> None:
        """--offline asks nothing; a response that cannot be read is a
        WARNING naming where it was read from, and the gate renders on."""
        flags = ["--offline"] if how == "offline" else ["--rxode2-api", str(tmp_path / "nope")]
        proc = run(
            rscript_with_render_stack,
            VIGNETTES_R,
            "--worktree",
            self._plain_worktree(tmp_path),
            "--skip-install",
            "--jobs",
            "1",
            *flags,
            "--results",
            tmp_path / "results.jsonl",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        lines = proc.stdout.splitlines()
        at = next(i for i, line in enumerate(lines) if line.startswith("--- rxode2 the workers"))
        if how == "offline":
            assert lines[at + 1] == "--- rxode2 CI installs: not checked (--offline) ---"
        else:
            assert lines[at + 1].startswith(
                f"WARNING: rxode2: cannot read {tmp_path / 'nope'} (cannot open file"
            )
            assert lines[at + 1].endswith("; the build CI renders with is not compared.")
        assert lines[at + 2].startswith("--- rendering 1 vignettes")

    @staticmethod
    def _libs_with_libsonly(rscript: str, tmp_path: Path) -> Path:
        """``tmp_path/ci-lib``, holding the package libsonly, which no other
        library has."""
        libs = tmp_path / "ci-lib"
        libs.mkdir()
        src = tmp_path / "libsonly"
        for rel, text in {
            "DESCRIPTION": (
                "Package: libsonly\nVersion: 0.0.1\nTitle: L\nDescription: L.\n"
                "License: MIT\nAuthor: A\nMaintainer: A <a@example.org>\n"
            ),
            "NAMESPACE": "export(libsonly_ok)\n",
            "R/ok.R": "libsonly_ok <- function() TRUE\n",
        }.items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text)
        installed = run(
            rscript,
            "-e",
            f"install.packages({str(src)!r}, lib = {str(libs)!r}, repos = NULL,"
            " type = 'source', quiet = TRUE)",
        )
        assert (libs / "libsonly").is_dir(), installed.stdout + installed.stderr
        return libs

    def test_libs_go_first_on_the_workers_path(
        self, rscript_with_render_stack: str, tmp_path: Path
    ) -> None:
        """A package only --libs holds loads in the workers, which have the
        library first on their path and in their R_LIBS. --libs is relative
        here: it is read from the directory the gate started in, not the
        worktree it moves into."""
        libs = self._libs_with_libsonly(rscript_with_render_stack, tmp_path)
        record = tmp_path / "record.txt"
        chunk = (
            "library(libsonly)\nstopifnot(libsonly_ok())\n"
            "writeLines(c(find.package('libsonly'), .libPaths()[1],"
            f" strsplit(Sys.getenv('R_LIBS'), ':')[[1]][1]), {str(record)!r})"
        )
        proc = run(
            rscript_with_render_stack,
            VIGNETTES_R,
            "--worktree",
            self._plain_worktree(tmp_path, chunk),
            "--skip-install",
            "--jobs",
            "1",
            "--libs",
            "ci-lib",
            "--offline",
            "--results",
            tmp_path / "results.jsonl",
            cwd=tmp_path,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert proc.stdout.startswith(f"--- --libs: {libs} first on the library path ---\n")
        assert record.read_text().splitlines() == [str(libs / "libsonly"), str(libs), str(libs)]

    def test_libs_go_first_into_the_description_only_library(
        self, rscript_with_render_stack: str, tmp_path: Path
    ) -> None:
        """With a DESCRIPTION the workers see only the DESCRIPTION-only
        library. Its links for rxode2, which the user library has too, and
        for libsonly, which only --libs has, both point into --libs, and the
        worker loads libsonly through it."""
        libs = self._libs_with_libsonly(rscript_with_render_stack, tmp_path)
        _, _, rxode2 = self._rxode2_here(rscript_with_render_stack)
        (libs / "rxode2").symlink_to(rxode2)
        record = tmp_path / "record.txt"
        wt = tmp_path / "wt"
        files = {
            "DESCRIPTION": (
                "Package: gatepkg\nVersion: 0.0.1\nTitle: Gate\nDescription: Gate test.\n"
                "License: MIT\nAuthor: A\nMaintainer: A <a@example.org>\n"
                "Suggests: nlmixr2lib, rxode2, knitr, rmarkdown, libsonly\n"
            ),
            "NAMESPACE": "export(gate_answer)\n",
            "R/answer.R": "gate_answer <- function() 42\n",
            "vignettes/articles/linked.Rmd": _article(
                "linked",
                "library(libsonly)\nlib <- .libPaths()[1]\n"
                "writeLines(c(basename(lib), Sys.readlink(file.path(lib, 'rxode2')),"
                f" Sys.readlink(file.path(lib, 'libsonly'))), {str(record)!r})",
            ),
        }
        for rel, text in files.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(text)
        proc = run(
            rscript_with_render_stack,
            VIGNETTES_R,
            "--worktree",
            wt,
            "--jobs",
            "1",
            "--libs",
            libs,
            "--offline",
            "--results",
            tmp_path / "results.jsonl",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "--- DESCRIPTION-only library path: " in proc.stdout
        assert record.read_text().splitlines() == [
            "desc-lib",
            str(libs / "rxode2"),
            str(libs / "libsonly"),
        ]

    def test_libs_that_are_not_a_directory_exit_2(
        self, rscript_with_callr: str, tmp_path: Path
    ) -> None:
        """A typo must not render against the wrong rxode2 and pass."""
        proc = run(
            rscript_with_callr,
            VIGNETTES_R,
            "--worktree",
            tmp_path,
            "--skip-install",
            "--libs",
            tmp_path / "nope",
        )
        assert (proc.returncode, proc.stdout) == (
            2,
            f"--libs names {tmp_path / 'nope'}, which is not a directory\n",
        )

    @staticmethod
    def _lib_with_pinned(rscript: str, tmp_path: Path, sha: str) -> Path:
        """``tmp_path/pin-lib``, holding the package pinned, whose DESCRIPTION
        records RemoteSha ``sha`` as a GitHub install does."""
        libs = tmp_path / "pin-lib"
        libs.mkdir()
        src = tmp_path / "pinned"
        for rel, text in {
            "DESCRIPTION": (
                "Package: pinned\nVersion: 0.0.1\nTitle: P\nDescription: P.\n"
                "License: MIT\nAuthor: A\nMaintainer: A <a@example.org>\n"
                f"RemoteType: github\nRemoteSha: {sha}\n"
            ),
            "NAMESPACE": "",
        }.items():
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text)
        installed = run(
            rscript,
            "-e",
            f"install.packages({str(src)!r}, lib = {str(libs)!r}, repos = NULL,"
            " type = 'source', quiet = TRUE)",
        )
        assert (libs / "pinned").is_dir(), installed.stdout + installed.stderr
        return libs

    @pytest.mark.parametrize("given", ["66fa3d07", "66FA3D07258BF3084C9C8064A643C64EEEED401C"])
    def test_expect_sha_passes_the_build_it_names(
        self, rscript_with_callr: str, tmp_path: Path, given: str
    ) -> None:
        """An abbreviation, or the full SHA in either case, matches the
        RemoteSha the package records; the gate says so and goes on."""
        sha = "66fa3d07258bf3084c9c8064a643c64eeeed401c"
        libs = self._lib_with_pinned(rscript_with_callr, tmp_path, sha)
        proc = run(
            rscript_with_callr,
            VIGNETTES_R,
            "--worktree",
            tmp_path,
            "--skip-install",
            "--libs",
            libs,
            "--expect-sha",
            f"pinned={given}",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert proc.stdout == (
            f"--- --libs: {libs} first on the library path ---\n"
            f"--- --expect-sha: pinned is RemoteSha {sha}, as asked ---\n"
            "--- no DESCRIPTION found; falling back to the full library path ---\n"
            "no vignettes found under vignettes/articles/; nothing to validate\n"
        )

    def test_expect_sha_stops_on_another_build(
        self, rscript_with_callr: str, tmp_path: Path
    ) -> None:
        """A library that drifted from the build asked for stops the gate
        before anything is installed or rendered (exit 2), naming both."""
        sha = "1f74899217700a3535ebeacaccb15d8dbfc8298f"
        libs = self._lib_with_pinned(rscript_with_callr, tmp_path, sha)
        proc = run(
            rscript_with_callr,
            VIGNETTES_R,
            "--worktree",
            tmp_path,
            "--libs",
            libs,
            "--expect-sha",
            "pinned=66fa3d07",
        )
        assert (proc.returncode, proc.stdout.splitlines()[1:]) == (
            2,
            [
                f"--expect-sha: pinned at {libs / 'pinned'} is RemoteSha {sha}, not 66fa3d07;"
                " the library is not the build this gate was asked to render with"
            ],
        )

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            (
                "pinned=zz",
                "--expect-sha needs <package>=<sha of 7 to 40 hex digits>[,...], not 'pinned=zz'",
            ),
            (
                "pinned=66fa3d",
                "--expect-sha needs <package>=<sha of 7 to 40 hex digits>[,...],"
                " not 'pinned=66fa3d'",
            ),
            (
                "nopkg=66fa3d07",
                "--expect-sha: nopkg is not on the library path, so it is not build 66fa3d07",
            ),
        ],
        ids=["not-hex", "too-short", "not-installed"],
    )
    def test_expect_sha_refuses_what_it_cannot_check(
        self, rscript_with_callr: str, tmp_path: Path, spec: str, expected: str
    ) -> None:
        """A SHA too short to name one commit, or a package the library path
        does not have, is exit 2: a pin that checks nothing must not pass."""
        proc = run(
            rscript_with_callr,
            VIGNETTES_R,
            "--worktree",
            tmp_path,
            "--skip-install",
            "--expect-sha",
            spec,
        )
        assert (proc.returncode, proc.stdout) == (2, expected + "\n")


REMOTE_GATE = SKILL_DIR / "remote_vignette_gate.sh"
RX_SHA = "66fa3d07258bf3084c9c8064a643c64eeeed401c"
LC_SHA = "e2db156d4a36d3b8f9d73b54784b860482800f88"
IMAGE_ID = "f0cad0c723712f2d8ff506a00aa8e7254a2ef53fd8982eeffaad131e87316f12"
PINNED_LIB = f"rxode2-{RX_SHA[:12]}_lincmt-{LC_SHA[:12]}_img-{IMAGE_ID[:12]}"

# A host reached over ssh, played locally: ssh runs its command under the fake host's $HOME;
# docker maps the container's paths back to the host's, logs the gate's command line, and
# writes one record where the gate would; curl answers the r-universe and GitHub queries.
FAKE_SSH = """\
#!/bin/bash
while [[ "$1" == -o ]]; do shift 2; done
echo "$1" >> "$FAKE_LOG.hosts"
shift
if [[ -n "$FAKE_SHIP_FAIL" && "$*" == *"tar -C"* ]]; then
  # The transfer starts on the host (its directory is made), then the connection drops.
  cd "$FAKE_HOME" && HOME="$FAKE_HOME" bash -c "$*"
  exit 255
fi
if [[ -n "$FAKE_FETCH_FAIL" && "$*" == *results.jsonl* ]]; then exit 255; fi
cd "$FAKE_HOME" && HOME="$FAKE_HOME" exec bash -c "$*"
"""
FAKE_DOCKER = """\
#!/bin/bash
case "$1" in
  image) [[ -z "$FAKE_NO_IMAGE" ]] || exit 1; echo "sha256:$FAKE_IMAGE_ID" ;;
  rm)
    echo "docker $*" >> "$FAKE_LOG"
    # As removing a container stops what runs in it.
    if [[ -f "$FAKE_LOG.pid" ]]; then kill "$(cat "$FAKE_LOG.pid")" 2>/dev/null; fi ;;
  run)
    shift; maps=()
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -v) maps+=("$2"); shift 2 ;;
        --name|--user|-e) shift 2 ;;
        --rm|--init) shift ;;
        *) break ;;
      esac
    done
    shift
    args=()
    for a in "$@"; do
      for m in "${maps[@]}"; do
        host=${m%%:*}; rest=${m#*:}; a=${a//${rest%%:*}/$host}
      done
      args+=("$a")
    done
    printf '%s\\n' "${args[*]}" >> "$FAKE_LOG"
    if [[ -n "$FAKE_SLEEP" ]]; then
      sleep "$FAKE_SLEEP" & echo $! > "$FAKE_LOG.pid"; touch "$FAKE_LOG.rendering"; wait
    fi
    for ((i = 0; i < ${#args[@]}; i++)); do
      [[ "${args[i]}" == --results ]] && results=${args[i+1]}
      [[ "${args[i]}" == --worktree ]] && tree=${args[i+1]}
    done
    (cd "$tree" && find . | sort) > "$FAKE_LOG.tree"
    echo "{\\"ok\\":${FAKE_OK:-true},\\"file\\":\\"a.Rmd\\"}" > "$results"
    echo "SUMMARY: rendered on the fake host"
    exit "${FAKE_RC:-0}" ;;
esac
"""
FAKE_CURL = f"""\
#!/bin/bash
case "$*" in
  *r-universe.dev*/rxode2lincmt*) echo '{{"RemoteSha": "{LC_SHA}"}}' ;;
  *r-universe.dev*/rxode2*) echo '{{"RemoteSha": "{RX_SHA}"}}' ;;
  *api.github.com*) echo '{{"sha": "{RX_SHA}"}}' ;;
  *) exit 22 ;;
esac
"""


def _fake_host(tmp_path: Path, **env: str) -> tuple[dict[str, str], Path, Path]:
    """(environment, log, the host's $HOME), with the pinned library already built there."""
    for tool in ("zstd", "jq", "flock", "tar"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is not on PATH")
    home, log = tmp_path / "host-home", tmp_path / "host.log"
    lib = home / "nlmixr2lib-gate" / "libs" / PINNED_LIB
    lib.mkdir(parents=True)
    (lib / "BUILD-INFO").write_text("built\tbefore the test\n")
    bin_dir = _bin_dir(
        tmp_path, "host-bin", {"ssh": FAKE_SSH, "docker": FAKE_DOCKER, "curl": FAKE_CURL}
    )
    full = {
        **_env_with_first(bin_dir),
        "FAKE_HOME": str(home),
        "FAKE_LOG": str(log),
        "FAKE_IMAGE_ID": IMAGE_ID,
        **env,
    }
    return full, log, home


def _package_tree(root: Path) -> Path:
    """A worktree holding a package, one article, git metadata and a nested worktree."""
    for rel, text in {
        "DESCRIPTION": "Package: gatepkg\nVersion: 0.0.1\n",
        "vignettes/articles/a.Rmd": "---\ntitle: a\n---\n",
        ".git": "gitdir: /elsewhere\n",
        ".claude/worktrees/other/DESCRIPTION": "Package: other\n",
        ".worktrees/other/DESCRIPTION": "Package: other\n",
    }.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


class TestRemoteVignetteGate:
    """remote_vignette_gate.sh against a host played locally: no network, no container."""

    def test_help(self) -> None:
        proc = run("bash", REMOTE_GATE, "--help")
        assert proc.returncode == 0
        assert proc.stdout.startswith("Run the parallel vignette gate")

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["--bogus"], "unknown argument --bogus"),
            (["--jobs", "0"], "--jobs needs a whole number of at least 1, not '0'"),
            (["--timeout"], "missing value for --timeout"),
            (["--rxode2", "xyz"], "--rxode2 needs a commit SHA (7 to 40 hex digits), not 'xyz'"),
            (
                ["--remote-dir", "/abs"],
                "--remote-dir must be a plain path relative to the host's $HOME, not '/abs'",
            ),
        ],
        ids=["unknown", "jobs", "no-value", "sha", "remote-dir"],
    )
    def test_bad_arguments_exit_2(self, tmp_path: Path, args: list[str], message: str) -> None:
        env, log, _ = _fake_host(tmp_path)
        wt = _package_tree(tmp_path / "wt")
        proc = run("bash", REMOTE_GATE, "--worktree", wt, *args, env=env)
        assert (proc.returncode, proc.stderr) == (2, f"remote_vignette_gate: {message}\n")
        assert not log.exists(), "nothing reaches the host on a usage error"

    def test_ships_the_tree_pins_the_build_and_brings_the_results_back(
        self, tmp_path: Path
    ) -> None:
        """The tree arrives without .git or nested worktrees (.claude itself,
        which holds skills, ships as the local gate sees it); the gate runs
        with the pinned library first and --expect-sha naming both commits
        CI installs; the record comes back to --results; the host is left
        with nothing of the run but the pinned library."""
        env, log, home = _fake_host(tmp_path)
        wt = _package_tree(tmp_path / "wt")
        results, gate_log = tmp_path / "out" / "results.jsonl", tmp_path / "out" / "gate.log"
        proc = run(
            "bash",
            REMOTE_GATE,
            "--worktree",
            wt,
            "--host",
            "idlehost",
            "--jobs",
            "5",
            "--only",
            "a",
            "--results",
            results,
            "--log",
            gate_log,
            env=env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert results.read_text() == '{"ok":true,"file":"a.Rmd"}\n'
        assert "SUMMARY: rendered on the fake host\n" in proc.stdout
        assert "SUMMARY: rendered on the fake host\n" in gate_log.read_text()
        gate_args = log.read_text().splitlines()[0].split()
        run_dir = Path(gate_args[1]).parent
        assert gate_args == [
            "Rscript",
            str(run_dir / "verify_vignettes_parallel.R"),
            "--worktree",
            str(run_dir / "tree"),
            "--libs",
            str(home / "nlmixr2lib-gate" / "libs" / PINNED_LIB),
            "--expect-sha",
            f"rxode2={RX_SHA},rxode2lincmt={LC_SHA}",
            "--jobs",
            "5",
            "--timeout",
            "900",
            "--results",
            str(run_dir / "results.jsonl"),
            "--only",
            "a",
        ]
        assert Path(f"{log}.tree").read_text().splitlines() == [
            ".",
            "./.claude",
            "./DESCRIPTION",
            "./vignettes",
            "./vignettes/articles",
            "./vignettes/articles/a.Rmd",
        ]
        assert set(Path(f"{log}.hosts").read_text().split()) == {"idlehost"}
        assert sorted(p.name for p in (home / "nlmixr2lib-gate").iterdir()) == ["libs", "runs"]
        assert list((home / "nlmixr2lib-gate" / "runs").iterdir()) == []

    def test_keep_leaves_the_run_on_the_host(self, tmp_path: Path) -> None:
        env, _, home = _fake_host(tmp_path)
        wt = _package_tree(tmp_path / "wt")
        proc = run(
            "bash",
            REMOTE_GATE,
            "--worktree",
            wt,
            "--keep",
            "--results",
            tmp_path / "r.jsonl",
            env=env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        (run_dir,) = (home / "nlmixr2lib-gate" / "runs").iterdir()
        assert (run_dir / "results.jsonl").read_text() == '{"ok":true,"file":"a.Rmd"}\n'
        assert (run_dir / "tree" / "DESCRIPTION").is_file()

    @pytest.mark.parametrize(("gate_rc", "ok", "expected"), [(1, "false", 1), (2, "false", 2)])
    def test_the_gates_verdict_is_passed_on(
        self, tmp_path: Path, gate_rc: int, ok: str, expected: int
    ) -> None:
        """A failed article (1) and a setup failure such as --expect-sha's (2)
        reach the caller as the gate gave them, with the results fetched."""
        env, _, _ = _fake_host(tmp_path, FAKE_RC=str(gate_rc), FAKE_OK=ok)
        wt = _package_tree(tmp_path / "wt")
        results = tmp_path / "r.jsonl"
        proc = run("bash", REMOTE_GATE, "--worktree", wt, "--results", results, env=env)
        assert proc.returncode == expected, proc.stdout + proc.stderr
        assert results.read_text() == '{"ok":false,"file":"a.Rmd"}\n'

    def test_a_killed_container_is_exit_3(self, tmp_path: Path) -> None:
        """137, the code of a container killed for memory, judged nothing."""
        env, _, _ = _fake_host(tmp_path, FAKE_RC="137")
        wt = _package_tree(tmp_path / "wt")
        proc = run("bash", REMOTE_GATE, "--worktree", wt, "--results", tmp_path / "r", env=env)
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert proc.stderr.endswith(
            "remote_vignette_gate: the gate on banksy ended with exit 137 (ssh or docker failed,"
            " or the container was killed)\n"
        )

    def test_an_interrupt_stops_the_render_and_clears_the_host(self, tmp_path: Path) -> None:
        """TERM during a render stops it at once (exit 130), rather than once
        the render ends, and the container and the run directory go."""
        env, log, home = _fake_host(tmp_path, FAKE_SLEEP="60")
        wt = _package_tree(tmp_path / "wt")
        proc = subprocess.Popen(
            ["bash", str(REMOTE_GATE), "--worktree", str(wt), "--results", str(tmp_path / "r")],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        rendering = Path(f"{log}.rendering")
        for _ in range(300):
            if rendering.exists() or proc.poll() is not None:
                break
            time.sleep(0.1)
        assert rendering.exists(), proc.communicate(timeout=10)
        proc.terminate()
        _, stderr = proc.communicate(timeout=20)
        assert proc.returncode == 130, stderr
        assert any(
            line.startswith("docker rm -f nlmixr2lib-gate-")
            for line in log.read_text().splitlines()
        )
        assert list((home / "nlmixr2lib-gate" / "runs").iterdir()) == []
        sleeper = int(Path(f"{log}.pid").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(sleeper, 0)

    def test_a_failed_transfer_is_exit_3_and_leaves_nothing(self, tmp_path: Path) -> None:
        env, log, home = _fake_host(tmp_path, FAKE_SHIP_FAIL="1")
        wt = _package_tree(tmp_path / "wt")
        proc = run("bash", REMOTE_GATE, "--worktree", wt, "--results", tmp_path / "r", env=env)
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert f"remote_vignette_gate: could not ship {wt} to banksy:" in proc.stderr
        assert list((home / "nlmixr2lib-gate" / "runs").iterdir()) == []
        (removed,) = log.read_text().splitlines()  # no gate ran, only the cleanup
        assert removed.startswith("docker rm -f nlmixr2lib-gate-")

    def test_a_missing_image_is_exit_3_before_anything_ships(self, tmp_path: Path) -> None:
        env, log, home = _fake_host(tmp_path, FAKE_NO_IMAGE="1")
        wt = _package_tree(tmp_path / "wt")
        proc = run("bash", REMOTE_GATE, "--worktree", wt, "--results", tmp_path / "r", env=env)
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert "image nlmixr2lib-gate:2026-12-24 is not on " in proc.stderr
        assert not (home / "nlmixr2lib-gate" / "runs").exists()
        assert not log.exists()

    @pytest.mark.parametrize("gate_rc", [0, 1])
    def test_results_that_cannot_be_fetched_stay_on_the_host(
        self, tmp_path: Path, gate_rc: int
    ) -> None:
        """A connection lost after the render is exit 3 even when the gate
        passed, and the run directory, the only copy, is kept and named."""
        env, _, home = _fake_host(
            tmp_path, FAKE_FETCH_FAIL="1", FAKE_RC=str(gate_rc), REMOTE_GATE_FETCH_WAIT="0"
        )
        wt = _package_tree(tmp_path / "wt")
        results, gate_log = tmp_path / "r.jsonl", tmp_path / "gate.log"
        proc = run(
            "bash", REMOTE_GATE, "--worktree", wt, "--results", results, "--log", gate_log, env=env
        )
        (run_dir,) = (home / "nlmixr2lib-gate" / "runs").iterdir()
        message = (
            f"remote_vignette_gate: could not fetch the results (gate exit {gate_rc}); they are"
            f" kept in banksy:nlmixr2lib-gate/runs/{run_dir.name}\n"
        )
        assert (proc.returncode, proc.stderr) == (3, message)
        assert gate_log.read_text().endswith(message)
        assert (run_dir / "results.jsonl").read_text() == '{"ok":true,"file":"a.Rmd"}\n'
        assert not results.exists()
        assert not Path(f"{results}.part").exists()

    def test_a_failure_replaces_an_earlier_runs_results_and_log(self, tmp_path: Path) -> None:
        env, _, _ = _fake_host(tmp_path, FAKE_NO_IMAGE="1")
        wt = _package_tree(tmp_path / "wt")
        results, gate_log = tmp_path / "r.jsonl", tmp_path / "gate.log"
        results.write_text('{"ok":true,"file":"old.Rmd"}\n')
        gate_log.write_text("SUMMARY: an earlier run\n")
        proc = run(
            "bash", REMOTE_GATE, "--worktree", wt, "--results", results, "--log", gate_log, env=env
        )
        assert proc.returncode == 3, proc.stdout + proc.stderr
        assert not results.exists()
        assert gate_log.read_text() == (
            "remote_vignette_gate: could not prepare the pinned rxode2 library on banksy\n"
        )

    def test_prepare_only_leaves_the_last_results_and_log(self, tmp_path: Path) -> None:
        env, log, _ = _fake_host(tmp_path)
        wt = _package_tree(tmp_path / "wt")
        results, gate_log = tmp_path / "r.jsonl", tmp_path / "gate.log"
        results.write_text("results\n")
        gate_log.write_text("log\n")
        proc = run(
            "bash",
            REMOTE_GATE,
            "--worktree",
            wt,
            "--prepare-only",
            "--results",
            results,
            "--log",
            gate_log,
            env=env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (results.read_text(), gate_log.read_text()) == ("results\n", "log\n")
        assert not log.exists(), "nothing rendered"


class TestVignetteHost:
    """--vignette-host renders step 9 through remote_vignette_gate.sh, and is
    recorded with the run's inputs."""

    def test_it_excludes_vignette_libs(self, repo: Path, tmp_path: Path) -> None:
        (tmp_path / "lib").mkdir()
        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            "--vignette-host",
            "banksy",
            "--vignette-libs",
            tmp_path / "lib",
            "--yes",
        )
        assert (proc.returncode, proc.stderr) == (
            2,
            "ERROR: --vignette-libs names a library here and --vignette-host renders elsewhere;"
            " give one of them\n",
        )

    def test_a_run_renders_on_the_host_and_finish_refuses_another(
        self, repo: Path, tmp_path: Path
    ) -> None:
        update_main(repo, {"DESCRIPTION": "Package: gatepkg\nVersion: 0.0.1\n"}, "Add DESCRIPTION")
        env, _, _ = _fake_host(tmp_path)
        r_log, flags = tmp_path / "r-stages.log", tmp_path / "flags"
        flags.mkdir()
        bin_dir = _bin_dir(tmp_path, "bin", {"Rscript": _stub_rscript(r_log, flags)})
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
        proc = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            "--skip-push",
            "--yes",
            "--vignette-host",
            "idlehost",
            env=env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "    host=idlehost  timeout=900s/vignette\n" in proc.stdout
        assert "vignettes" not in r_log.read_text().split(), "the local validator did not run"
        wt = repo / ".worktrees" / CONSOLIDATION
        results = git(
            wt, "rev-parse", "--path-format=absolute", "--git-path", "vignette-results.jsonl"
        ).strip()
        assert Path(results).read_text() == '{"ok":true,"file":"a.Rmd"}\n'
        inputs = git(wt, "rev-parse", "--path-format=absolute", "--git-path", "merge-inputs")
        assert "\nvignette-host\tidlehost\n" in Path(inputs.strip()).read_text()
        assert (
            "\n- [x] Every vignette under `vignettes/articles/` rendered before the push, on"
            " `idlehost` against the rxode2 build CI installs (`--vignette-host`)\n"
        ) in proc.stdout
        refused = run(
            "bash",
            MERGE_BRANCHES,
            "--repo",
            repo,
            "--branch-name",
            CONSOLIDATION,
            "--skip-push",
            "--finish",
            "--vignette-host",
            "otherhost",
            env=env,
        )
        assert (refused.returncode, refused.stderr) == (
            2,
            "ERROR: --finish uses the run's --vignette-host idlehost; --vignette-host otherhost"
            " conflicts with it.\n",
        )

    def test_a_host_failure_is_exit_8_and_finish_keeps_the_host_or_renders_here(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A host that fails before it renders stops the run as any failed
        gate does, with the reason and the --finish command. --finish alone
        goes back to the recorded host; with --vignette-libs it renders here."""
        update_main(repo, {"DESCRIPTION": "Package: gatepkg\nVersion: 0.0.1\n"}, "Add DESCRIPTION")
        env, host_log, _ = _fake_host(tmp_path, FAKE_NO_IMAGE="1")
        r_log, flags = tmp_path / "r-stages.log", tmp_path / "flags"
        flags.mkdir()
        bin_dir = _bin_dir(tmp_path, "bin", {"Rscript": _stub_rscript(r_log, flags)})
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
        base = ["bash", MERGE_BRANCHES, "--repo", repo, "--branch-name", CONSOLIDATION]
        base.append("--skip-push")
        failed = run(*base, "--yes", "--vignette-host", "idlehost", env=env)
        assert failed.returncode == 8, failed.stdout + failed.stderr
        assert (
            "    remote_vignette_gate: could not prepare the pinned rxode2 library on idlehost\n"
        ) in failed.stderr
        assert "--finish" in failed.stderr
        again = run(*base, "--finish", env=env)
        assert again.returncode == 8, again.stdout + again.stderr
        assert set(Path(f"{host_log}.hosts").read_text().split()) == {"idlehost"}
        assert "vignettes" not in r_log.read_text().split()
        (tmp_path / "lib").mkdir()
        here = run(*base, "--finish", "--vignette-libs", tmp_path / "lib", env=env)
        assert here.returncode == 0, here.stdout + here.stderr
        assert "vignettes" in r_log.read_text().split(), "the local validator ran"
