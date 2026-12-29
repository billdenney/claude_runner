"""union_register_yaml.py, and the merge's use of it: registers kept as one YAML file per entry.

``-X theirs`` keeps one side of a register entry two branches touched; the
union rebuilds the entry from the base's and each branch's own change. The
end-to-end cases run merge_branches.sh as an operator does, without R.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from ._git_world import git
from ._merge_skill_repo import (
    SKILL_DIR,
    consolidate,
    load_helper,
    new_repo,
    push_more,
    push_task_branch,
    run,
    run_helper,
    update_main,
)

ury: Any = load_helper("union_register_yaml")
COV = "data-raw/registers/covariates"
PAR = "data-raw/registers/parameters"
NO_R = ("--skip-r-regen", "--skip-check", "--skip-vignettes")
WT = {
    "names": ["WT"],
    "type": "continuous",
    "units": "kg",
    "description": "Body weight. Time-fixed.",
    "source_aliases": [{"alias": "BW", "note": "Base 2000.", "from": "bullet"}],
    "example_models": ["Base_2000_x.R", "Old_2001_y.R"],
    "notes": "Base note.",
}


def entry(**changes: Any) -> str:
    text: str = ury.dump({**WT, **changes})
    return text


def make_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **more: str) -> Path:
    return new_repo(tmp_path, monkeypatch, {f"{COV}/WT.yaml": entry(), "NEWS.md": "# x\n", **more})


def union(
    repo: Path, wt: Path, *flags: str | Path, branch: str = "c"
) -> subprocess.CompletedProcess[str]:
    return run_helper("union_register_yaml.py", "--repo", repo, "--branch", branch, *flags)


def read(wt: Path, path: str) -> dict[str, Any]:
    found: dict[str, Any] = yaml.safe_load((wt / path).read_text())
    return found


def test_every_branchs_additions_to_one_entry_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    for name in ("a", "b"):
        changed = entry(
            names=["WT", f"WT_{name.upper()}"],
            source_aliases=[*WT["source_aliases"], {"alias": f"W{name}", "from": "bullet"}],
            example_models=[*WT["example_models"], f"{name.upper()}_2020_{name}.R"],
            notes=f"Base note. Note of {name}.",
        )
        push_task_branch(repo, f"claude/{name}", {f"{COV}/WT.yaml": changed}, name)
    wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], "c")
    assert "A_2020_a.R" not in (wt / COV / "WT.yaml").read_text()
    proc = union(repo, wt)
    assert proc.returncode == 0, proc.stderr
    assert "HAND UNION" not in proc.stdout
    got = read(wt, f"{COV}/WT.yaml")
    assert got["names"] == ["WT", "WT_A", "WT_B"]
    assert [a["alias"] for a in got["source_aliases"]] == ["BW", "Wa", "Wb"]
    assert got["example_models"] == [*WT["example_models"], "A_2020_a.R", "B_2020_b.R"]
    assert got["notes"] == "Base note. Note of a. Note of b."
    # Run again, it changes nothing.
    before = (wt / COV / "WT.yaml").read_bytes()
    assert "0 differed from the union" in union(repo, wt).stdout
    assert (wt / COV / "WT.yaml").read_bytes() == before


def test_removals_renames_and_corrections_are_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    push_task_branch(
        repo,
        "claude/a",
        {f"{COV}/WT.yaml": entry(example_models=["Base_2000_x.R", "New_2001_y.R"])},
        "rename a model",
    )
    push_task_branch(
        repo,
        "claude/b",
        {f"{COV}/WT.yaml": entry(description="Body weight. Time-varying.", units="g")},
        "correct the description",
    )
    push_task_branch(
        repo,
        "claude/d",
        {f"{COV}/WT.yaml": entry(description="Body weight. Time-fixed. Baseline.")},
        "extend the description",
    )
    wt = consolidate(repo, [f"origin/claude/{n}" for n in "abd"], "c")
    assert union(repo, wt).returncode == 0
    got = read(wt, f"{COV}/WT.yaml")
    assert got["example_models"] == ["Base_2000_x.R", "New_2001_y.R"]
    assert got["description"] == "Body weight. Time-varying. Baseline."
    assert got["units"] == "g"


def test_two_branches_adding_one_canonical_become_one_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    for name, kind, words in (("a", "binary", "Longer words of a."), ("b", "count", "Of b.")):
        text = ury.dump(
            {
                "names": ["XX"],
                "type": kind,
                "description": words,
                "example_models": f"{name.upper()}_2020_{name}.R",
                "notes": f"Note of {name}.",
                "gloss": f"gloss {name}",
            }
        )
        push_task_branch(repo, f"claude/{name}", {f"{COV}/XX.yaml": text}, name)
    wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], "c")
    report = tmp_path / "report.md"
    proc = union(repo, wt, "--report", report)
    assert proc.returncode == 0, proc.stderr
    assert read(wt, f"{COV}/XX.yaml") == {
        "names": ["XX"],
        "type": "binary",
        "description": "Longer words of a.",
        "example_models": ["A_2020_a.R", "B_2020_b.R"],
        "notes": "Note of a. Note of b.",
        "gloss": "gloss a",
    }
    text = report.read_text()
    assert f"## {COV}/XX.yaml: type\n" in text and "````\ncount\n````" in text
    assert f"## {COV}/XX.yaml: description\n" in text and "````\nOf b.\n````" in text
    assert "gloss b" not in text and "gloss b" in proc.stdout


def test_conflicting_rewordings_keep_the_first_and_report_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    for name in ("a", "b"):
        push_task_branch(
            repo, f"claude/{name}", {f"{COV}/WT.yaml": entry(notes=f"Reworded by {name}.")}, name
        )
    wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], "c")
    report = tmp_path / "report.md"
    assert "HAND UNION NEEDED: 1 field(s)" in union(repo, wt, "--report", report).stdout
    assert read(wt, f"{COV}/WT.yaml")["notes"] == "Reworded by a."
    assert "Reworded by b." in report.read_text()


def test_a_branch_from_before_the_base_renamed_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prefix change: e_wt.yaml became cov_wt.yaml, its name and prose with it."""
    long = "Effect of weight on clearance as an exponent. Used by many models. Reference 70 kg."
    old = {"names": ["e_wt"], "role": f"`e_wt`. {long}", "example_models": ["A_2000_a.R"]}
    repo = make_repo(tmp_path, monkeypatch, **{f"{PAR}/e_wt.yaml": ury.dump(old)})
    changed = {**old, "names": ["e_wt", "e_wt_vc"], "role": f"`e_wt`. {long} And on volume."}
    changed["example_models"] = ["A_2000_a.R", "B_2020_b.R"]
    push_task_branch(repo, "claude/b", {f"{PAR}/e_wt.yaml": ury.dump(changed)}, "b")
    git(repo, "mv", f"{PAR}/e_wt.yaml", f"{PAR}/cov_wt.yaml")
    new = {**old, "names": ["cov_wt"], "role": f"`cov_wt`. {long}"}
    update_main(repo, {f"{PAR}/cov_wt.yaml": ury.dump(new)}, "rename the prefix")
    # git sees too little in common for a rename, so it reports modify/delete.
    proc = merge(repo, "--yes", *NO_R)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    wt = repo / ".worktrees" / "c"
    assert not (wt / PAR / "e_wt.yaml").exists()
    assert read(wt, f"{PAR}/cov_wt.yaml") == {
        "names": ["cov_wt", "e_wt_vc"],
        "role": f"`cov_wt`. {long} And on volume.",
        "example_models": ["A_2000_a.R", "B_2020_b.R"],
    }


def test_a_new_file_for_a_name_another_file_has_is_folded_into_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    family = {"names": ["QT", "QTC"], "type": "continuous", "example_models": "A_2020_a.R"}
    single = {"names": ["QTC"], "type": "continuous", "example_models": "B_2020_b.R"}
    push_task_branch(repo, "claude/a", {f"{COV}/QT.yaml": ury.dump(family)}, "a")
    push_task_branch(repo, "claude/b", {f"{COV}/QTC.yaml": ury.dump(single)}, "b")
    wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], "c")
    checked = union(repo, wt, "--check")
    assert checked.returncode == 1
    assert f"QTC is registered by both {COV}/QT.yaml and {COV}/QTC.yaml" in checked.stdout
    assert union(repo, wt).returncode == 0
    assert not (wt / COV / "QTC.yaml").exists()
    assert read(wt, f"{COV}/QT.yaml") == {
        "names": ["QT", "QTC"],
        "type": "continuous",
        "example_models": ["A_2020_a.R", "B_2020_b.R"],
    }
    assert union(repo, wt, "--check").returncode == 0


def test_a_removed_entry_stays_removed_unless_another_side_changed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch, **{f"{COV}/HT.yaml": entry(names=["HT"])})
    for name, paths in (("a", ["WT", "HT"]),):
        git(repo, "checkout", "-q", "-b", f"claude/{name}", "main")
        git(repo, "rm", "-q", *(f"{COV}/{p}.yaml" for p in paths))
        git(repo, "commit", "-qm", "drop")
        git(repo, "push", "-q", "origin", f"claude/{name}")
        git(repo, "checkout", "-q", "main")
    update_main(repo, {f"{COV}/WT.yaml": entry(units="lb")}, "main edits WT")
    git(repo, "fetch", "-q", "origin")
    wt = repo / ".worktrees" / "c"
    git(repo, "worktree", "add", "-q", "-b", "c", str(wt), "origin/main")
    git(wt, "merge", "-q", "--no-ff", "--no-edit", "-s", "ours", "origin/claude/a")
    proc = union(repo, wt)
    assert proc.returncode == 0, proc.stderr
    assert not (wt / COV / "HT.yaml").exists()
    assert read(wt, f"{COV}/WT.yaml")["units"] == "lb"
    assert f"{COV}/WT.yaml: (whole entry) (origin/claude/a)" in proc.stdout


def remove(repo: Path, branch: str, path: str) -> None:
    git(repo, "checkout", "-q", "-b", branch, "main")
    git(repo, "rm", "-q", path)
    git(repo, "commit", "-qm", f"drop {path}")
    git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "main")


def test_a_removed_entry_is_not_taken_for_one_of_similar_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git pairs FOO, which the base removed, with BAR, which it added."""
    foo = entry(names=["FOO"], source_aliases=[], example_models=["Foo_2000_x.R"])
    bar = entry(names=["BAR"], source_aliases=[], example_models=["Bar_2000_x.R"])
    repo = make_repo(tmp_path, monkeypatch, **{f"{COV}/FOO.yaml": foo})
    changed = entry(names=["FOO"], source_aliases=[], example_models=["Foo_2000_x.R", "M_2020_z.R"])
    push_task_branch(repo, "claude/a", {f"{COV}/FOO.yaml": changed}, "a")
    git(repo, "rm", "-q", f"{COV}/FOO.yaml")
    update_main(repo, {f"{COV}/BAR.yaml": bar}, "FOO goes, BAR comes")
    wt = consolidate(repo, ["origin/claude/a"], "c")
    proc = union(repo, wt)
    assert proc.returncode == 0, proc.stderr
    assert read(wt, f"{COV}/BAR.yaml")["example_models"] in (["Bar_2000_x.R"], "Bar_2000_x.R")
    assert not (wt / COV / "FOO.yaml").exists()
    assert f"{COV}/FOO.yaml: (whole entry) (origin/claude/a)" in proc.stdout


def test_a_repeated_key_stops_the_union(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    text = "names: X\nexample_models:\n- One_2020_x.R\nexample_models:\n- Two_2020_x.R\n"
    push_task_branch(repo, "claude/a", {f"{COV}/X.yaml": text}, "a")
    wt = consolidate(repo, ["origin/claude/a"], "c")
    for flags in ((), ("--check",)):
        proc = union(repo, wt, *flags)
        said = proc.stdout + proc.stderr
        assert proc.returncode == (1 if flags else 2) or flags, said
        assert f"{COV}/X.yaml" in said
        assert "found the key 'example_models' twice" in said
    assert f"{COV}/X.yaml of origin/claude/a is not valid YAML" in union(repo, wt).stderr


def test_a_new_file_folded_into_a_base_entry_leaves_the_bases_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch, **{f"{COV}/QT.yaml": entry(names=["QT", "QTC"])})
    longer = "Fridericia-corrected only, as this one study used it. " * 3
    added = entry(names=["QTC"], description=longer.strip(), reference_category="x", notes="New.")
    push_task_branch(repo, "claude/a", {f"{COV}/QTC.yaml": added}, "a")
    wt = consolidate(repo, ["origin/claude/a"], "c")
    proc = union(repo, wt)
    assert proc.returncode == 0, proc.stderr
    got = read(wt, f"{COV}/QT.yaml")
    assert got["description"] == WT["description"]
    assert "reference_category" not in got
    assert got["notes"] == "Base note. New."
    assert "2 field(s) set aside" in proc.stdout


@pytest.mark.parametrize(("deleter", "editor"), [("a", "b"), ("b", "a")])
def test_an_edited_entry_outlives_a_removal_whichever_branch_sorts_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleter: str, editor: str
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    remove(repo, f"claude/{deleter}", f"{COV}/WT.yaml")
    push_task_branch(repo, f"claude/{editor}", {f"{COV}/WT.yaml": entry(units="g")}, "edit")
    proc = merge(repo, "--yes", *NO_R)
    assert proc.returncode == 9, proc.stdout + proc.stderr
    assert read(repo / ".worktrees" / "c", f"{COV}/WT.yaml")["units"] == "g"
    assert f"{COV}/WT.yaml: (whole entry) (origin/claude/{deleter})" in proc.stdout


def test_check_reports_a_lost_model_and_a_file_that_does_not_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    models = [*WT["example_models"], "A_2020_a.R"]
    push_task_branch(repo, "claude/a", {f"{COV}/WT.yaml": entry(example_models=models)}, "a")
    wt = consolidate(repo, ["origin/claude/a"], "c")
    assert union(repo, wt, "--check").returncode == 0
    (wt / COV / "WT.yaml").write_text(entry())
    (wt / COV / "HT.yaml").write_text("names: [HT\n")
    proc = union(repo, wt, "--check")
    assert proc.returncode == 1
    assert "A_2020_a.R is in no covariates entry; added by origin/claude/a" in proc.stdout
    assert f"{COV}/HT.yaml is not valid YAML" in proc.stdout


@pytest.mark.parametrize("bad", ["names: [WT\n", "- a list\n"])
def test_a_branch_whose_entry_is_no_mapping_stops_the_union(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    push_task_branch(repo, "claude/a", {f"{COV}/WT.yaml": bad}, "a")
    wt = consolidate(repo, ["origin/claude/a"], "c")
    proc = union(repo, wt)
    assert proc.returncode == 2
    assert f"{COV}/WT.yaml of origin/claude/a is not" in proc.stderr


def test_an_empty_merge_set_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    push_task_branch(repo, "claude/a", {f"{COV}/WT.yaml": entry(units="g")}, "a")
    wt = consolidate(repo, [], "c")
    assert union(repo, wt).returncode == 2


def test_the_dump_is_what_r_writes() -> None:
    """A single y or n is quoted and a logical is yes or no, as R's yaml package does."""
    value = {"names": ["N_ARM"], "source_aliases": [{"alias": "N"}], "titre": True}
    assert ury.dump(value) == "names:\n- N_ARM\nsource_aliases:\n- alias: 'N'\ntitre: yes\n"


def merge(repo: Path, *flags: str) -> subprocess.CompletedProcess[str]:
    return run(
        "bash", SKILL_DIR / "merge_branches.sh", "--repo", repo, "--branch-name", "c", *flags
    )


def test_a_run_unions_the_yaml_registers_and_leaves_the_frozen_markdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen = "### WT\n\n- **Example models:** `Base_2000_x.R`.\n\n### WT\n"
    repo = make_repo(tmp_path, monkeypatch, **{"inst/references/covariate-columns.md": frozen})
    for name in ("a", "b"):
        models = [*WT["example_models"], f"{name.upper()}_2020_{name}.R"]
        files = {
            f"{COV}/WT.yaml": entry(example_models=models),
            f"inst/modeldb/{name.upper()}_2020_{name}.R": f"# {name}\n",
        }
        push_task_branch(repo, f"claude/{name}", files, f"Add {name} model")
    proc = merge(repo, "--yes", *NO_R)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    wt = repo / ".worktrees" / "c"
    want = [*WT["example_models"], "A_2020_a.R", "B_2020_b.R"]
    assert read(wt, f"{COV}/WT.yaml")["example_models"] == want
    assert (wt / "inst/references/covariate-columns.md").read_text() == frozen
    assert "covariate-columns.md" not in proc.stdout.split("Merge summary")[1].split("PR title")[0]

    # A later round starts from the consolidation's entry.
    push_task_branch(
        repo,
        "claude/d",
        {f"{COV}/WT.yaml": entry(example_models=[*WT["example_models"], "D_2020_d.R"])},
        "Add d model",
    )
    folded = merge(repo, "--fold-in", "--yes", *NO_R)
    assert folded.returncode == 0, folded.stdout + folded.stderr
    assert read(wt, f"{COV}/WT.yaml")["example_models"] == [*want, "D_2020_d.R"]


def test_a_run_with_wording_set_aside_stops_and_finish_checks_the_hand_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    for name in ("a", "b"):
        changed = entry(
            notes=f"Reworded by {name}.",
            example_models=[*WT["example_models"], f"{name.upper()}_2020_{name}.R"],
        )
        push_task_branch(repo, f"claude/{name}", {f"{COV}/WT.yaml": changed}, name)
    proc = merge(repo, "--yes", *NO_R)
    assert proc.returncode == 9, proc.stdout + proc.stderr
    wt = repo / ".worktrees" / "c"
    (wt / COV / "WT.yaml").write_text(entry(notes="Reworded by a. Reworded by b."))
    git(wt, "commit", "-qam", "hand union that drops the models")
    lost = merge(repo, "--finish", "--hand-union-done")
    assert lost.returncode == 9, lost.stdout + lost.stderr
    assert "B_2020_b.R is in no covariates entry" in lost.stdout
    accepted = merge(repo, "--finish", "--hand-union-done", "--accept-verifier-losses")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr


def test_an_entry_one_branch_removed_and_another_changed_does_not_fail_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, monkeypatch)
    git(repo, "checkout", "-q", "-b", "claude/a", "main")
    git(repo, "rm", "-q", f"{COV}/WT.yaml")
    git(repo, "commit", "-qm", "drop WT")
    git(repo, "push", "-q", "origin", "claude/a")
    git(repo, "checkout", "-q", "main")
    push_task_branch(repo, "claude/b", {f"{COV}/WT.yaml": entry(units="g"), "b.R": "b\n"}, "b")
    proc = merge(repo, "--yes", *NO_R)
    assert proc.returncode == 9, proc.stdout + proc.stderr
    assert "    failed:    0\n" in proc.stdout
    assert (repo / ".worktrees" / "c" / "b.R").exists()


def test_a_branch_that_edits_a_frozen_markdown_register_stops_the_survey(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    md = "inst/references/parameter-names.md"
    repo = make_repo(tmp_path, monkeypatch, **{md: "### ka\n"})
    push_task_branch(repo, "claude/a", {md: "### ka\n\n### kb\n"}, "a")
    push_more(repo, "claude/a", {"x.R": "x\n"}, "more")
    proc = merge(repo, "--yes", *NO_R)
    assert proc.returncode == 4
    assert f"origin/claude/a edits a markdown register that origin/main keeps as YAML: {md}" in (
        proc.stderr
    )
    assert not (repo / ".worktrees" / "c").exists()


def test_names_and_patterns_are_written_as_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R writes a list of one as a scalar. A branch that did so to an entry it
    changed, or to one it added, leaves both as lists in the consolidation."""
    repo = make_repo(tmp_path, monkeypatch)
    changed = entry(names="WT", example_models=[*WT["example_models"], "New_2002_z.R"])
    assert changed.startswith("names: WT\n")
    added = entry(names="HT", source_aliases=[], example_models="New_2002_z.R", units="cm")
    shape = ury.dump({"pattern": "lkp_<tissue>", "kind": "pattern", "notes": "A shape."})
    push_task_branch(
        repo,
        "claude/a",
        {f"{COV}/WT.yaml": changed, f"{COV}/HT.yaml": added, f"{PAR}/_lkp.yaml": shape},
        "Add New 2002",
    )
    wt = consolidate(repo, ["origin/claude/a"], "c")
    proc = union(repo, wt)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert read(wt, f"{COV}/WT.yaml")["names"] == ["WT"]
    assert read(wt, f"{COV}/WT.yaml")["example_models"][-1] == "New_2002_z.R"
    assert read(wt, f"{COV}/HT.yaml")["names"] == ["HT"]
    assert read(wt, f"{PAR}/_lkp.yaml")["pattern"] == ["lkp_<tissue>"]
