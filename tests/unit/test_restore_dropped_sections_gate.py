"""The merge-set gate in the runner-merge-claude-branches restore script.

`restore_dropped_sections.py` repairs `### CANONICAL` blocks that `-X theirs`
drops during a large consolidation merge. Without a gate it also RESURRECTS
blocks that were removed on purpose, which is worse than the loss it repairs:
on an 80-branch nlmixr2lib round (2026-09-12) it proposed 31 blocks of which 20
were pre-rename spellings `main` had deliberately renamed away.

Three things must be skipped, and each has its own test below:

  (a) blocks from branches outside the merge set: not merged into the
      consolidation branch, or pushed to after it was merged (then only the
      merged part counts; merge_set.py decides both)
  (b) blocks a branch merely INHERITED from its own fork point (so `main`
      renamed them afterwards) rather than added
  (c) blocks removed by a repair commit on the consolidation branch itself
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ._git_world import isolate_git

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "src/claude_task_runner/skills/runner-merge-claude-branches/restore_dropped_sections.py"
)

REGISTER = "refs.md"


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return out.stdout


def write_register(repo: Path, names: list[str]) -> None:
    body = "# Register\n\n## Section A\n\n"
    for n in names:
        body += f"### {n} (**canonical for {n}**)\n- **Type:** x\n\n"
    (repo / REGISTER).write_text(body, encoding="utf-8")


def commit(repo: Path, msg: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", msg)


@pytest.fixture(autouse=True)
def _developer_git_config_that_would_break_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A developer's global git config that signs every commit with a program that fails.

    It is in place before the ``repo`` fixture runs, which must therefore isolate itself from it.
    """
    hostile = tmp_path / "developer-gitconfig"
    hostile.write_text("[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(hostile))


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolate_git(tmp_path, monkeypatch)
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "t")
    write_register(r, ["KEEP_ME", "oldName"])
    commit(r, "base")
    # A task branch cut HERE inherits oldName without adding it.
    git(r, "branch", "task-inherits")
    # main then renames oldName -> NEW_NAME. A gate-less restore puts the old
    # spelling back, because it is absent from both main and the merge result.
    write_register(r, ["KEEP_ME", "NEW_NAME"])
    commit(r, "rename oldName -> NEW_NAME")
    git(r, "branch", "-f", "origin-main-marker")
    return r


def run(repo: Path, branch: str, base: str = "main", file: str = REGISTER) -> tuple[int, str]:
    """Exit code and output of a --check run: 1 means something is missing."""
    out = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo",
            str(repo),
            "--branch",
            branch,
            "--base",
            base,
            "--pattern",
            "origin/claude/*",
            "--file",
            file,
            "--check",
        ],
        capture_output=True,
        text=True,
    )
    return out.returncode, out.stdout + out.stderr


def make_remote_branch(repo: Path, name: str, from_ref: str, names: list[str], msg: str) -> None:
    """Create refs/remotes/origin/claude/<name> carrying `names`."""
    git(repo, "checkout", "-q", "-b", f"_tmp_{name}", from_ref)
    write_register(repo, names)
    commit(repo, msg)
    sha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", f"refs/remotes/origin/claude/{name}", sha)
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", f"_tmp_{name}")


def test_inherited_rename_is_not_resurrected(repo: Path) -> None:
    """(b) A branch cut before a rename still carries the old spelling."""
    make_remote_branch(
        repo, "inherits", "task-inherits", ["KEEP_ME", "oldName", "BRANCH_ADDED"], "task work"
    )
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "--no-edit",
        "-X",
        "theirs",
        "refs/remotes/origin/claude/inherits",
    )
    # -X theirs took the branch's copy, so main's rename was rolled back here;
    # put the merged result back to main's spelling plus the branch's addition.
    write_register(repo, ["KEEP_ME", "NEW_NAME", "BRANCH_ADDED"])
    commit(repo, "reconcile")
    rc, out = run(repo, "consolidation")
    assert rc == 0, out
    assert "oldName" not in out, out
    assert "no dropped canonicals" in out, out


def test_genuine_loss_is_still_reported(repo: Path) -> None:
    """The gate must not silence a real merge loss.

    Modelled the way it actually happens: branch A adds a canonical; branch B
    is cut from a main that lacks it and rewrites the same region; merging B
    second with ``-X theirs`` takes B's copy and the block vanishes AT THE
    MERGE COMMIT. (Removing it in a later commit would be a deliberate
    retirement, which is a different case -- see the test below.)
    """
    make_remote_branch(repo, "adds", "main", ["KEEP_ME", "NEW_NAME", "REALLY_NEW"], "adds one")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other work")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "--no-edit",
        "-X",
        "theirs",
        "refs/remotes/origin/claude/adds",
    )
    git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "--no-edit",
        "-X",
        "theirs",
        "refs/remotes/origin/claude/clobbers",
    )
    assert "REALLY_NEW" not in (repo / REGISTER).read_text(), "fixture did not reproduce the loss"
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert "    REALLY_NEW  (## Section A)\n" in out, out
    assert run(repo, "consolidation", file=f"./{REGISTER}") == (rc, out)


@pytest.mark.parametrize(
    ("file", "message"),
    [
        ("../refs.md", "'../refs.md' is outside the repository"),
        (":refs.md", "':refs.md' starts with ':', which git reads as pathspec magic"),
        ("refs.md/", "'refs.md/' names a directory, not a file"),
    ],
    ids=["outside", "colon", "trailing-slash"],
)
def test_a_file_path_that_names_no_file_is_refused(repo: Path, file: str, message: str) -> None:
    """Refused before anything is read (exit 2): read as absent, it would make
    the restore check nothing and pass."""
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    assert run(repo, "consolidation", file=file) == (2, f"ERROR: (restore) --file: {message}\n")


def merge(repo: Path, name: str) -> None:
    git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "--no-edit",
        "-X",
        "theirs",
        f"refs/remotes/origin/claude/{name}",
    )


def test_non_ancestor_branch_is_skipped(repo: Path) -> None:
    """(a) A branch matching the pattern but never folded in contributes nothing."""
    make_remote_branch(repo, "merged", "main", ["KEEP_ME", "NEW_NAME", "THIS_ROUND"], "this")
    make_remote_branch(repo, "notmerged", "main", ["KEEP_ME", "NEW_NAME", "OTHER_ROUND"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    merge(repo, "merged")
    rc, out = run(repo, "consolidation")
    assert rc == 0, out
    assert "OTHER_ROUND" not in out, out
    assert "# merge-set gate: skipped 1 branch(es) that consolidation did not merge" in out, out


def test_a_consolidation_that_merged_nothing_is_an_error(repo: Path) -> None:
    """With no branch in the merge set there is nothing to restore from: a wrong --branch."""
    make_remote_branch(repo, "notmerged", "main", ["KEEP_ME", "NEW_NAME", "OTHER_ROUND"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    rc, out = run(repo, "consolidation")
    assert rc == 2, out
    assert out.endswith(
        "ERROR: (restore) no branch matching --pattern 'origin/claude/*' or given with"
        " --extra-ref is in the merge set of consolidation: it merged none of them, or main"
        " already has them\n"
    )


def test_a_branch_that_moved_on_contributes_the_part_that_was_merged(repo: Path) -> None:
    """(a) Its block lost in the merge comes back; the one it added later does not.

    The ancestry gate used to skip such a branch outright, so the loss of the
    block it had contributed went unrepaired and unreported.
    """
    make_remote_branch(repo, "moves", "main", ["KEEP_ME", "NEW_NAME", "MERGED_BLOCK"], "adds")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    merge(repo, "moves")
    merge(repo, "clobbers")
    assert "MERGED_BLOCK" not in (repo / REGISTER).read_text(), "fixture lost nothing"
    # The task goes on after the survey: one more block, on top of what was merged.
    make_remote_branch(
        repo,
        "moves",
        "refs/remotes/origin/claude/moves",
        ["KEEP_ME", "NEW_NAME", "MERGED_BLOCK", "LATER_BLOCK"],
        "adds later",
    )
    git(repo, "checkout", "-q", "consolidation")
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert "    MERGED_BLOCK  (## Section A)\n" in out, out
    assert "LATER_BLOCK" not in out, out
    assert "# merge-set gate: origin/claude/moves moved on after consolidation merged it;" in out


def test_deliberate_rename_on_the_branch_is_skipped(repo: Path) -> None:
    """(c) A rename applied by a repair commit must not be undone on re-run."""
    make_remote_branch(repo, "ratio", "main", ["KEEP_ME", "NEW_NAME", "OLD_SPELLING"], "adds")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "--no-edit",
        "-X",
        "theirs",
        "refs/remotes/origin/claude/ratio",
    )
    # The merge kept OLD_SPELLING; a repair commit then renames it.
    write_register(repo, ["KEEP_ME", "NEW_NAME", "BETTER_SPELLING"])
    commit(repo, "apply operator naming ruling")
    rc, out = run(repo, "consolidation")
    assert rc == 0, out
    assert "OLD_SPELLING" not in out, out
    assert "deliberate rename/retire" in out, out


def test_a_backticked_or_prose_heading_is_restored_too(repo: Path) -> None:
    """A lost block under a backticked heading (``### `prob_<endpoint>```) or a
    prose heading is restored like any other, keyed with its backticks as
    nlmixr2lib's register parsers read it."""
    added = ["KEEP_ME", "NEW_NAME", "`prob_<endpoint>`", "Why kon is not canonical"]
    make_remote_branch(repo, "adds", "main", added, "adds two")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    merge(repo, "adds")
    merge(repo, "clobbers")
    assert "prob_" not in (repo / REGISTER).read_text(), "fixture did not reproduce the loss"
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert (
        "# 2 canonical(s) dropped by the merge and missing from refs.md:\n"
        "    `prob_<endpoint>`  (## Section A)\n"
        "    Why kon is not canonical  (## Section A)\n"
    ) in out, out


def test_a_canonical_two_branches_added_differently_names_the_other_copy(
    repo: Path, tmp_path: Path
) -> None:
    """Both copies were lost; one is restored, and the other's text is printed,
    and appended to the hand-union report, instead of being skipped without a
    word."""
    make_remote_branch(repo, "first", "main", ["KEEP_ME", "NEW_NAME", "TWICE"], "first")
    make_remote_branch(repo, "second", "main", ["KEEP_ME", "NEW_NAME", "TWICE"], "second")
    git(repo, "checkout", "-q", "-b", "_tmp_second", "refs/remotes/origin/claude/second")
    text = (
        (repo / REGISTER)
        .read_text()
        .replace(
            "### TWICE (**canonical for TWICE**)\n- **Type:** x",
            "### TWICE (**canonical for TWICE**)\n- **Type:** y, as the second branch words it",
        )
    )
    (repo / REGISTER).write_text(text)
    commit(repo, "second wording")
    git(
        repo,
        "update-ref",
        "refs/remotes/origin/claude/second",
        git(repo, "rev-parse", "HEAD").strip(),
    )
    git(repo, "checkout", "-q", "main")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    for name in ("first", "second", "clobbers"):
        merge(repo, name)
    assert "TWICE" not in (repo / REGISTER).read_text(), "fixture did not reproduce the loss"
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert "    TWICE  (## Section A)\n" in out, out
    assert (
        "# TWICE: claude/second added it too, worded differently; the restore takes"
        " claude/first's copy. Union this one by hand:\n"
        "    ### TWICE (**canonical for TWICE**)\n"
        "    - **Type:** y, as the second branch words it\n"
    ) in out, out
    report = tmp_path / "hand-union.md"
    report.write_text("# Hand union needed in the union file\n")
    restored = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo",
            str(repo),
            "--branch",
            "consolidation",
            "--base",
            "main",
            "--file",
            REGISTER,
            "--report",
            str(report),
        ],
        capture_output=True,
        text=True,
    )
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert "### TWICE (**canonical for TWICE**)\n- **Type:** x\n" in (repo / REGISTER).read_text()
    assert report.read_text() == (
        "# Hand union needed in the union file\n"
        "# Hand union needed in refs.md\n"
        "\n"
        "Two merged branches added each canonical below in different words, and the\n"
        "merge lost both. The restore put the first branch's copy back; the other is\n"
        "below, verbatim. Union it into the register by hand, keeping each source's\n"
        "attribution, and commit.\n"
        "\n"
        "## TWICE\n"
        "\n"
        "### claude/second's copy (the register has claude/first's)\n"
        "\n"
        "In the register:\n"
        "\n"
        "````\n"
        "### TWICE (**canonical for TWICE**)\n"
        "- **Type:** x\n"
        "````\n"
        "\n"
        "In that copy:\n"
        "\n"
        "````\n"
        "### TWICE (**canonical for TWICE**)\n"
        "- **Type:** y, as the second branch words it\n"
        "````\n"
        "\n"
    )


@pytest.mark.parametrize("heading", ["BETA, ALPHA", "BETA", "GAMMA, ALPHA"])
def test_a_later_copy_whose_heading_leads_with_another_name_reaches_the_report(
    repo: Path, tmp_path: Path, heading: str
) -> None:
    """A second copy of a restored ``### ALPHA, BETA`` block is that block's
    copy whatever its heading leads with: the names reordered, only some of
    them, or a new name beside one of them. Its words are printed and reach
    the hand-union report, the Notes line only it carries included, and no
    second block declaring ALPHA or BETA is inserted."""
    make_remote_branch(repo, "first", "main", ["KEEP_ME", "NEW_NAME", "ALPHA, BETA"], "first")
    make_remote_branch(repo, "second", "main", ["KEEP_ME", "NEW_NAME", heading], "second")
    git(repo, "checkout", "-q", "-b", "_tmp_second", "refs/remotes/origin/claude/second")
    second = f"### {heading} (**canonical for {heading}**)\n- **Type:** x\n"
    worded = second + "- **Notes:** only claude/second says this\n"
    (repo / REGISTER).write_text((repo / REGISTER).read_text().replace(second, worded))
    commit(repo, "second wording")
    git(
        repo,
        "update-ref",
        "refs/remotes/origin/claude/second",
        git(repo, "rev-parse", "HEAD").strip(),
    )
    git(repo, "checkout", "-q", "main")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    for name in ("first", "second", "clobbers"):
        merge(repo, name)
    assert "ALPHA" not in (repo / REGISTER).read_text(), "fixture did not reproduce the loss"
    shown = "".join(f"    {line}" for line in worded.splitlines(keepends=True))
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert (
        "# 1 canonical(s) dropped by the merge and missing from refs.md:\n"
        "    ALPHA  (## Section A)\n"
    ) in out, out
    assert (
        "# ALPHA: claude/second added it too, worded differently; the restore takes"
        " claude/first's copy. Union this one by hand:\n" + shown
    ) in out, out
    report = tmp_path / "hand-union.md"
    restored = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo",
            str(repo),
            "--branch",
            "consolidation",
            "--base",
            "main",
            "--file",
            REGISTER,
            "--report",
            str(report),
        ],
        capture_output=True,
        text=True,
    )
    assert restored.returncode == 0, restored.stdout + restored.stderr
    text = (repo / REGISTER).read_text()
    assert "### ALPHA, BETA (**canonical for ALPHA, BETA**)\n- **Type:** x\n\n" in text
    assert text.count("ALPHA") == 2, text
    assert "GAMMA" not in text, text
    assert report.read_text().endswith(
        "## ALPHA\n"
        "\n"
        "### claude/second's copy (the register has claude/first's)\n"
        "\n"
        "In the register:\n"
        "\n"
        "````\n"
        "### ALPHA, BETA (**canonical for ALPHA, BETA**)\n"
        "- **Type:** x\n"
        "````\n"
        "\n"
        "In that copy:\n"
        "\n"
        f"````\n{worded}````\n"
        "\n"
    )


def test_a_later_copy_that_also_declares_a_base_name_is_compared(repo: Path) -> None:
    """``### baseN, ALPHA`` is a copy of the restored ``### ALPHA`` block though
    it leads with a name the base has: it is compared and printed at its first
    name the base lacks, not skipped because its first name is the base's."""
    write_register(repo, ["KEEP_ME", "NEW_NAME", "baseN"])
    commit(repo, "main registers baseN")
    make_remote_branch(repo, "first", "main", ["KEEP_ME", "NEW_NAME", "baseN", "ALPHA"], "first")
    make_remote_branch(repo, "second", "main", ["KEEP_ME", "NEW_NAME", "baseN, ALPHA"], "second")
    git(repo, "checkout", "-q", "-b", "_tmp_keeps", "main")
    text = (repo / REGISTER).read_text()
    (repo / REGISTER).write_text(text.replace("for baseN**", "for baseN, reworded**"))
    commit(repo, "reword baseN")
    git(
        repo,
        "update-ref",
        "refs/remotes/origin/claude/keeps",
        git(repo, "rev-parse", "HEAD").strip(),
    )
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    for name in ("first", "second", "keeps"):
        merge(repo, name)
    assert "ALPHA" not in (repo / REGISTER).read_text(), "fixture did not reproduce the loss"
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert (
        "# ALPHA: claude/second added it too, worded differently; the restore takes"
        " claude/first's copy. Union this one by hand:\n"
        "    ### baseN, ALPHA (**canonical for baseN, ALPHA**)\n"
        "    - **Type:** x\n"
        "# 1 canonical(s) dropped by the merge and missing from refs.md:\n"
        "    ALPHA  (## Section A)\n"
    ) in out, out


def test_a_reworded_base_canonical_is_never_a_copy(repo: Path) -> None:
    """A branch that only rewords the base's ``### fm_a`` added nothing, so it
    is no copy of the restored ``### fm_b, fm_a`` block, which declares fm_a
    too: the restore says nothing about it."""
    write_register(repo, ["KEEP_ME", "NEW_NAME", "fm_a"])
    commit(repo, "main registers fm_a")
    make_remote_branch(repo, "first", "main", ["KEEP_ME", "NEW_NAME", "fm_b, fm_a"], "first")
    git(repo, "checkout", "-q", "-b", "_tmp_second", "main")
    text = (repo / REGISTER).read_text()
    (repo / REGISTER).write_text(text.replace("for fm_a**", "for fm_a, reworded**"))
    commit(repo, "reword fm_a")
    git(
        repo,
        "update-ref",
        "refs/remotes/origin/claude/second",
        git(repo, "rev-parse", "HEAD").strip(),
    )
    git(repo, "checkout", "-q", "main")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    for name in ("first", "second", "clobbers"):
        merge(repo, name)
    assert "fm_a" not in (repo / REGISTER).read_text(), "fixture did not reproduce the loss"
    rc, out = run(repo, "consolidation")
    assert (rc, out) == (
        1,
        "# 1 canonical(s) dropped by the merge and missing from refs.md:\n"
        "    fm_b  (## Section A)\n",
    )


def test_an_unreadable_base_is_an_error_not_an_empty_register(repo: Path) -> None:
    """A base whose register cannot be read stops the restore with exit 2:
    read as empty, every name the base has would look added by a branch."""
    make_remote_branch(repo, "adds", "main", ["KEEP_ME", "NEW_NAME", "ADDED"], "adds one")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    merge(repo, "adds")
    blob = git(repo, "rev-parse", f"main:{REGISTER}").strip()
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    rc, out = run(repo, "consolidation")
    assert rc == 2, out
    assert f"GitError: git cat-file blob main:{REGISTER} failed" in out, out


def test_a_restored_multi_name_heading_loses_none_of_its_names(repo: Path) -> None:
    """A restored multi-name heading's other names count as present: none is
    reported as dropped from a heading the restore put back."""
    added = ["KEEP_ME", "NEW_NAME", "MULTI_A, MULTI_B"]
    make_remote_branch(repo, "adds", "main", added, "adds one")
    make_remote_branch(repo, "clobbers", "main", ["KEEP_ME", "NEW_NAME", "UNRELATED"], "other")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    merge(repo, "adds")
    merge(repo, "clobbers")
    rc, out = run(repo, "consolidation")
    assert rc == 1, out
    assert "# 1 canonical(s) dropped by the merge and missing from refs.md:\n" in out, out
    assert "    MULTI_A  (## Section A)\n" in out, out
    assert "HEADER-NAME LOST" not in out, out


@pytest.mark.parametrize(
    ("heading", "kept"),
    [
        ("fm_a, fm_b", "fm_a (**canonical for fm_a, reworded**)"),
        ("fm_b, fm_a", "fm_a (**canonical for fm_a, reworded**)"),
        ("fm_a, fm_b", "fm_z, fm_a (**canonical for fm_a, reworded**)"),
    ],
    ids=["after", "before", "survivor-not-first"],
)
def test_a_name_lost_from_a_surviving_heading_goes_to_the_report(
    repo: Path, tmp_path: Path, heading: str, kept: str
) -> None:
    """The block is there under its other name, so the repair is the heading;
    it is printed and, with --report, added to the hand-union report, wherever
    the branch put the new name in the heading, and the message quotes the
    merged heading as it stands. Nothing is inserted: a block headed
    ``### fm_b, fm_a`` beside the surviving ``### fm_a`` would declare fm_a
    twice."""
    write_register(repo, ["KEEP_ME", "NEW_NAME", "fm_a"])
    commit(repo, "main registers fm_a")
    make_remote_branch(repo, "adds", "main", ["KEEP_ME", "NEW_NAME", heading], "adds fm_b")
    git(repo, "checkout", "-q", "-b", "_tmp_keeps", "main")
    text = (repo / REGISTER).read_text()
    (repo / REGISTER).write_text(text.replace("### fm_a (**canonical for fm_a**)", f"### {kept}"))
    commit(repo, "reword fm_a")
    git(
        repo,
        "update-ref",
        "refs/remotes/origin/claude/keeps",
        git(repo, "rev-parse", "HEAD").strip(),
    )
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "consolidation", "main")
    merge(repo, "adds")
    merge(repo, "keeps")
    merged = (repo / REGISTER).read_text()
    assert "fm_b" not in merged, "fixture did not reproduce the loss"
    report = tmp_path / "hand-union.md"
    out = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo",
            str(repo),
            "--branch",
            "consolidation",
            "--base",
            "main",
            "--file",
            REGISTER,
            "--report",
            str(report),
        ],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert (
        "# HEADER-NAME LOST (repair by hand, not a block insert): 'fm_b' was added to the"
        f" '### {kept}' header by claude/adds and is missing from the merged header\n"
    ) in out.stdout
    assert "# no dropped canonicals in refs.md\n" in out.stdout
    assert (repo / REGISTER).read_text() == merged
    assert report.read_text().endswith(
        "## fm_a\n"
        "\n"
        "### heading name fm_b, which claude/adds added\n"
        "\n"
        "In the register:\n"
        "\n"
        "````\n"
        f"### {kept}\n"
        "````\n"
        "\n"
        "In that branch's copy:\n"
        "\n"
        "````\n"
        f"### {heading} (**canonical for {heading}**)\n"
        "````\n"
        "\n"
    )
