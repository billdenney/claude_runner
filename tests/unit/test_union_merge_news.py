"""NEWS.md union-merge: bullet detection, and which bullets a merged branch added.

1. bullets() matched only "- ". Real NEWS.md files mix markers -- nlmixr2lib's
   older entries use "* " and newer ones "- " -- so 327 of 378 base bullets
   were invisible and every "* "-style branch addition was silently skipped.
   Ketharanathan 2023 pentobarbital went missing while the coverage check
   reported NEWS complete, because the check shared the blind spot.

2. Which branch bullets to re-apply used to be decided by parsing "Add <Author>
   <Year>" and looking for a shipped model file with that author and year. On
   the 2026-09-29 consolidation that gate was wrong both ways: it kept bullets
   from branches the merge left out, when another model shared their author and
   year ("Add Wang 2020 caspofungin" rode in on a shipped Wang 2020 model), and
   it dropped bullets whose file stem spells the author or year differently:
   a lettered year (Chen_2021a_tacrolimus.R) or a surname particle ("Le
   Marouille", Marouille_2021_palbociclib.R). The gate is now provenance: a
   bullet is re-applied when a branch in the merge set added it in the commit
   that was merged.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from ._git_world import git
from ._merge_skill_repo import (
    consolidate,
    load_helper,
    new_repo,
    push_more,
    push_task_branch,
    run_helper,
    update_main,
)

u: ModuleType = load_helper("union_merge_news")


class TestBulletDetection:
    def test_dash_marker(self) -> None:
        assert u.bullets("- Add Smith 2020 drug (link) -- adults.") == [
            "- Add Smith 2020 drug (link) -- adults."
        ]

    def test_star_marker(self) -> None:
        """The regression: "* " bullets were invisible."""
        assert u.bullets("* Add Smith 2020 drug (link) -- adults.") == [
            "* Add Smith 2020 drug (link) -- adults."
        ]

    def test_mixed_markers_in_one_file(self) -> None:
        text = "# development version\n\n- Add A 2024 x.\n\n* Add B 2019 y.\n"
        assert u.bullets(text) == ["- Add A 2024 x.", "* Add B 2019 y."]

    def test_wrapped_continuation_lines_are_kept(self) -> None:
        text = "- Add Smith 2020 drug (link) --\n  adults with disease.\n"
        assert u.bullets(text) == ["- Add Smith 2020 drug (link) --\n  adults with disease."]

    def test_non_bullet_prose_is_ignored(self) -> None:
        assert u.bullets("# development version\n\nSome prose.\n") == []


class TestKeyNormalisesMarker:
    def test_same_entry_either_marker_is_one_key(self) -> None:
        """Otherwise a branch's "* " entry duplicates main's "- " entry."""
        assert u.key("- Add Smith 2020 drug.") == u.key("* Add Smith 2020 drug.")

    def test_whitespace_and_case_normalised(self) -> None:
        assert u.key("-  Add   Smith 2020 Drug.") == u.key("- add smith 2020 drug.")

    def test_different_entries_differ(self) -> None:
        assert u.key("- Add Smith 2020 drug.") != u.key("- Add Jones 2021 drug.")


BASE_NEWS = "# development version\n\n- Add Base 2000 x model.\n"
# name -> (bullet, model file). Each branch adds its bullet and its model.
BRANCHES = {
    # Shipped, and shares author and year with the left-out branch below.
    "wang": ("- Add Wang 2020 voriconazole model.", "Wang_2020_voriconazole.R"),
    # Left out of the merge, as the awaiting-sidecar branches were.
    "wang-left-out": ("- Add Wang 2020 caspofungin model.", "Wang_2020_caspofungin.R"),
    # A lettered year: the stem says 2021a, the bullet 2021.
    "chen": ("- Add Chen 2021 tacrolimus model.", "Chen_2021a_tacrolimus.R"),
    # A surname particle: the bullet says "Le Marouille", the stem Marouille.
    "le-marouille": (
        "* Add Le Marouille 2021 palbociclib model.",
        "Marouille_2021_palbociclib.R",
    ),
    # Merged, then pushed to again after the survey.
    "kim": ("- Add Kim 2022 x model.", "Kim_2022_x.R"),
}
MERGED = ["kim", "le-marouille", "chen", "wang"]
AFTER_THE_MERGE = "- Add Kim 2022 y model."


@pytest.fixture(scope="module")
def news_union(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str]]:
    """The stdout of one union_merge_news.py run over the scenario, and NEWS.md after it."""
    with pytest.MonkeyPatch.context() as mp:
        repo = new_repo(tmp_path_factory.mktemp("news"), mp, {"NEWS.md": BASE_NEWS})
        for name, (bullet, model) in BRANCHES.items():
            news = BASE_NEWS.replace("\n\n", f"\n\n{bullet}\n\n", 1)
            files = {"NEWS.md": news, f"inst/modeldb/{model}": "# model\n"}
            push_task_branch(repo, f"claude/{name}", files, f"Add {model}")
        wt = consolidate(repo, [f"origin/claude/{name}" for name in MERGED], "news")
        # -X theirs kept only the last branch's copy.
        assert (wt / "NEWS.md").read_text() == BASE_NEWS.replace(
            "\n\n", f"\n\n{BRANCHES['wang'][0]}\n\n", 1
        ), "the fixture did not reproduce the loss"
        kim_news = BASE_NEWS.replace(
            "\n\n", f"\n\n{AFTER_THE_MERGE}\n\n{BRANCHES['kim'][0]}\n\n", 1
        )
        push_more(repo, "claude/kim", {"NEWS.md": kim_news}, "Add Kim 2022 y")
        git(repo, "fetch", "-q", "origin")
        proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert proc.stderr == ""
        yield proc.stdout, (wt / "NEWS.md").read_text()


def test_news_union_is_base_plus_what_each_merged_branch_added(
    news_union: tuple[str, str],
) -> None:
    """The four cases below, at once.

    The merged branches' bullets go under the heading in ref-name order, above
    the base's history.
    """
    _, news = news_union
    assert news == (
        "# development version\n\n"
        "- Add Chen 2021 tacrolimus model.\n\n"
        "- Add Kim 2022 x model.\n\n"
        "* Add Le Marouille 2021 palbociclib model.\n\n"
        "- Add Wang 2020 voriconazole model.\n\n"
        "- Add Base 2000 x model.\n"
    )


def test_a_left_out_branch_sharing_author_and_year_adds_nothing(
    news_union: tuple[str, str],
) -> None:
    """The old gate kept it: a shipped Wang 2020 model matched its author and year."""
    stdout, news = news_union
    assert "Wang 2020 caspofungin" not in news
    assert "# merge-set gate: skipped 1 branch(es) that news did not merge" in stdout


def test_a_lettered_year_is_kept(news_union: tuple[str, str]) -> None:
    """The old gate looked for "chen 2021" and found only "chen 2021a"."""
    assert "- Add Chen 2021 tacrolimus model." in news_union[1]


def test_a_surname_particle_is_kept(news_union: tuple[str, str]) -> None:
    """The old gate compared "lemarouille" with the stem's "marouille"."""
    assert "* Add Le Marouille 2021 palbociclib model." in news_union[1]


def test_a_branch_that_moved_on_adds_only_what_was_merged(news_union: tuple[str, str]) -> None:
    """Its later bullet names a model this merge does not ship."""
    stdout, news = news_union
    assert "- Add Kim 2022 x model." in news
    assert AFTER_THE_MERGE not in news
    assert "# merge-set gate: origin/claude/kim moved on after news merged it;" in stdout


def test_an_inherited_bullet_main_reworded_is_not_brought_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch's copy of an older bullet is main's history, not the branch's news.

    The old union read each branch's whole file, so a bullet main reworded
    after the branch forked came back in its old wording beside the new one:
    three such duplicates reached the 2026-09-29 merge. The rebuild says what it
    drops.
    """
    repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": BASE_NEWS})
    push_task_branch(
        repo,
        "claude/stale",
        {"NEWS.md": BASE_NEWS.replace("\n\n", "\n\n- Add Stale 2019 s model.\n\n", 1)},
        "Add Stale 2019",
    )
    reworded = BASE_NEWS.replace("Base 2000 x model", "Base 2000 x model (reworded)")
    update_main(repo, {"NEWS.md": reworded}, "reword")
    wt = consolidate(repo, ["origin/claude/stale"], "news")
    assert "- Add Base 2000 x model.\n" in (wt / "NEWS.md").read_text()

    proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
    assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
    assert (wt / "NEWS.md").read_text() == (
        "# development version\n\n- Add Stale 2019 s model.\n\n- Add Base 2000 x model (reworded).\n"
    )
    assert (
        "# dropping 1 bullet(s) that are neither on origin/main nor added by a merged branch:\n"
        "#   - Add Base 2000 x model.\n"
    ) in proc.stdout


REWORD_BASE = (
    "# development version\n\n"
    "- Add Base 2000 x model.\n\n"
    "- Add Old 1999 y model (doi:10.1000/wrong).\n\n"
    "- Add Gone 1998 z model.\n"
)


def _reword_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main_too: bool = False
) -> tuple[Path, Path]:
    """A branch that corrects one inherited bullet and deletes another, and a
    branch that adds a model; optionally main rewords the corrected bullet too."""
    repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": REWORD_BASE})
    fixed = (
        REWORD_BASE.replace("doi:10.1000/wrong", "doi:10.1000/right")
        .replace("- Add Gone 1998 z model.\n", "")
        .rstrip("\n")
        + "\n"
    )
    push_task_branch(repo, "claude/fix", {"NEWS.md": fixed}, "Correct the Old 1999 DOI")
    # Inserted right above the bullet claude/fix corrects, so the two hunks
    # conflict and -X theirs brings the old wording back, as on 2026-10-10.
    added = REWORD_BASE.replace("- Add Old", "- Add New 2024 w model.\n\n- Add Old")
    push_task_branch(repo, "claude/new", {"NEWS.md": added}, "Add New 2024")
    if main_too:
        update_main(
            repo,
            {"NEWS.md": REWORD_BASE.replace("doi:10.1000/wrong", "doi:10.1000/mains")},
            "main rewords Old 1999",
        )
    wt = consolidate(repo, ["origin/claude/fix", "origin/claude/new"], "news")
    return repo, wt


def test_a_bullet_a_branch_reworded_is_rewritten_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading only additions kept both wordings: the base's old one in place
    and the branch's new one at the top (seven such duplicates on 2026-10-10).
    The branch's rewording now replaces the old bullet where it stands, and a
    bullet it deleted is gone."""
    repo, wt = _reword_world(tmp_path, monkeypatch)
    assert "doi:10.1000/wrong" in (wt / "NEWS.md").read_text(), "the fixture did not reproduce it"
    proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
    assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
    assert (wt / "NEWS.md").read_text() == (
        "# development version\n\n"
        "- Add New 2024 w model.\n\n"
        "- Add Base 2000 x model.\n\n"
        "- Add Old 1999 y model (doi:10.1000/right).\n"
    )
    assert (
        "#   reworded by a merged branch: - Add Old 1999 y model (doi:10.1000/wrong)."
        in proc.stdout
    )
    assert "#   deleted by a merged branch: - Add Gone 1998 z model." in proc.stdout
    # Idempotent: a second run changes nothing.
    again = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news", "--check")
    assert again.returncode == 0, again.stdout


def test_a_rewording_of_a_bullet_main_also_changed_is_added_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main rewrote the same bullet after the branch forked, so the base has
    neither wording the branch saw. The base's wording stays, the branch's is
    added at the top, and the run names it for review."""
    repo, wt = _reword_world(tmp_path, monkeypatch, main_too=True)
    proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
    assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
    news = (wt / "NEWS.md").read_text()
    assert "- Add Old 1999 y model (doi:10.1000/mains)." in news
    assert news.index("- Add Old 1999 y model (doi:10.1000/right).") < news.index(
        "- Add Base 2000 x model."
    )
    assert (
        "# NOTE: origin/claude/fix rewords a bullet origin/main no longer has; its new wording"
        " is added at the top, check it against the base's own:"
        " - Add Old 1999 y model (doi:10.1000/right)."
    ) in proc.stdout


def _news(*items: str) -> str:
    return "# development version\n\n" + "\n\n".join(f"- {i}" for i in items) + "\n"


def _run_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base: str,
    first: tuple[str, str],
    second: tuple[str, str],
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Consolidate claude/<first> then claude/<second> and run the NEWS union."""
    repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": base})
    for name, text in (first, second):
        push_task_branch(repo, f"claude/{name}", {"NEWS.md": text}, f"Change {name}")
    wt = consolidate(repo, [f"origin/claude/{first[0]}", f"origin/claude/{second[0]}"], "news")
    proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
    return proc, wt


class TestWhatABranchDidToInheritedBullets:
    """The rewording pass must tell a moved, reworded or deleted bullet apart."""

    def test_a_bullet_a_branch_only_moved_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A reorder is not a deletion: the bullet is still in the branch's copy."""
        base = _news("A 2000 x.", "B 2001 y.", "C 2002 z.")
        proc, wt = _run_two(
            tmp_path,
            monkeypatch,
            base,
            ("mv", _news("C 2002 z.", "A 2000 x.", "B 2001 y.")),
            ("add", _news("N 2024 n.", "A 2000 x.", "B 2001 y.", "C 2002 z.")),
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "- C 2002 z." in (wt / "NEWS.md").read_text()
        assert "deleted by a merged branch" not in proc.stdout

    def test_a_new_bullet_above_a_fix_does_not_take_the_fixed_bullets_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Insert N above X and fix X to X': X' replaces X, N goes to the top."""
        base = _news("X 2000 doi:wrong.", "Y 2001 y.", "Z 2002 z.")
        proc, wt = _run_two(
            tmp_path,
            monkeypatch,
            base,
            ("fix", _news("N 2024 n.", "X 2000 doi:right.", "Y 2001 y.", "Z 2002 z.")),
            ("add", _news("M 2023 m.", "X 2000 doi:wrong.", "Y 2001 y.", "Z 2002 z.")),
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        # New bullets go on top in ref-name order (claude/add, then claude/fix).
        assert (wt / "NEWS.md").read_text() == _news(
            "M 2023 m.", "N 2024 n.", "X 2000 doi:right.", "Y 2001 y.", "Z 2002 z."
        )
        assert "#   reworded by a merged branch: - X 2000 doi:wrong." in proc.stdout

    def test_two_middle_bullets_a_branch_deleted_go_with_their_blank_lines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = _news("A 2000 a.", "B 2001 b.", "C 2002 c.", "D 2003 d.")
        proc, wt = _run_two(
            tmp_path,
            monkeypatch,
            base,
            ("del", _news("A 2000 a.", "D 2003 d.")),
            ("add", _news("A 2000 a.", "N 2024 n.", "B 2001 b.", "C 2002 c.", "D 2003 d.")),
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (wt / "NEWS.md").read_text() == _news("N 2024 n.", "A 2000 a.", "D 2003 d.")

    def test_two_branches_rewording_one_bullet_differently_keep_the_first_and_say_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = _news("X 2000 doi:wrong.", "Y 2001 y.")
        proc, wt = _run_two(
            tmp_path,
            monkeypatch,
            base,
            ("a", _news("X 2000 doi:right-a.", "Y 2001 y.")),
            ("b", _news("X 2000 doi:right-b.", "Y 2001 y.")),
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (wt / "NEWS.md").read_text() == _news("X 2000 doi:right-a.", "Y 2001 y.")
        assert (
            "# NOTE: origin/claude/b also changes a bullet another merged branch changed"
            in proc.stdout
        )

    def test_a_branch_that_deletes_most_of_the_history_stops_the_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A truncated NEWS.md on a branch is a mistake, not a dozen deletions."""
        many = [f"Old{k:02d} 19{k:02d} m." for k in range(15)]
        base = _news(*many)
        proc, _wt = _run_two(
            tmp_path,
            monkeypatch,
            base,
            ("trunc", _news(*many[:2])),
            ("add", _news("N 2024 n.", *many)),
        )
        assert proc.returncode == 2, proc.stdout
        assert "origin/claude/trunc deletes 13 of its 15 inherited bullets" in proc.stderr
        assert "# rebuilt" not in proc.stdout, "it must stop before rewriting NEWS.md"


class TestWhatTheMergeResultHasBeyondTheBase:
    """-X theirs can bring back what main removed, with every base bullet still present."""

    def _stale_world(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        """A branch cut before main deleted ``A``; the branch's copy still has it."""
        repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": _news("A 2000 a.", "B 2001 b.")})
        push_task_branch(
            repo,
            "claude/n",
            {"NEWS.md": _news("N 2024 n.", "A 2000 a.", "B 2001 b.")},
            "Add N",
        )
        update_main(repo, {"NEWS.md": _news("B 2001 b.")}, "main drops A")
        wt = consolidate(repo, ["origin/claude/n"], "news")
        assert "A 2000 a." in (wt / "NEWS.md").read_text(), "the fixture did not bring A back"
        return repo, wt

    def test_a_bullet_main_deleted_is_found_by_check_and_removed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, wt = self._stale_world(tmp_path, monkeypatch)

        checked = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news", "--check")
        assert (checked.returncode, checked.stderr) == (1, ""), checked.stdout
        assert "# bullets in the merge result that no merged branch or origin/main has: 1" in (
            checked.stdout
        )

        fixed = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
        assert (fixed.returncode, fixed.stderr) == (0, ""), fixed.stdout
        assert (wt / "NEWS.md").read_text() == _news("N 2024 n.", "B 2001 b.")
        assert "#   - A 2000 a." in fixed.stdout

        again = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news", "--check")
        assert (again.returncode, again.stderr) == (0, ""), again.stdout
        assert "# NEWS.md already complete; nothing to do" in again.stdout

    def test_a_line_main_added_that_the_branchs_copy_lacks_is_restored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A release heading is not a bullet, so only the base's own lines bring it back."""
        base = "# development version\n\n- A 2000 a.\n"
        repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": base})
        push_task_branch(
            repo,
            "claude/n",
            {"NEWS.md": "# development version\n\n- N 2024 n.\n\n- A 2000 a.\n"},
            "Add N",
        )
        update_main(
            repo,
            {"NEWS.md": "# development version\n\n# mypkg 1.0.0\n\n- A 2000 a.\n"},
            "main adds a release heading",
        )
        wt = consolidate(repo, ["origin/claude/n"], "news")
        assert "mypkg 1.0.0" not in (wt / "NEWS.md").read_text(), "the fixture did not lose it"

        checked = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news", "--check")
        assert (checked.returncode, checked.stderr) == (1, ""), checked.stdout
        assert "# non-bullet lines of origin/main missing from the merge result: 1" in (
            checked.stdout
        )

        fixed = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")
        assert (fixed.returncode, fixed.stderr) == (0, ""), fixed.stdout
        assert (wt / "NEWS.md").read_text() == (
            "# development version\n\n- N 2024 n.\n\n# mypkg 1.0.0\n\n- A 2000 a.\n"
        )


class TestABulletABranchReAdded:
    def test_a_bullet_main_had_deleted_and_a_branch_adds_again_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What a branch adds is judged against its fork point, not against main's history: a
        bullet missing from the fork and present in the branch is the branch's news, wherever it
        came from. It is not one of the bullets a stale copy brings back."""
        repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": _news("A 2000 a.", "B 2001 b.")})
        update_main(repo, {"NEWS.md": _news("B 2001 b.")}, "main drops A")
        push_task_branch(
            repo,
            "claude/readd",
            {"NEWS.md": _news("A 2000 a.", "B 2001 b.")},
            "Add A back",
            start="main",
        )
        wt = consolidate(repo, ["origin/claude/readd"], "news")

        fixed = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")

        assert (fixed.returncode, fixed.stderr) == (0, ""), fixed.stdout
        assert (wt / "NEWS.md").read_text() == _news("A 2000 a.", "B 2001 b.")
        assert "dropping" not in fixed.stdout
        again = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news", "--check")
        assert (again.returncode, again.stderr) == (0, ""), again.stdout


class TestABaseWithoutTheFile:
    def test_a_base_without_news_is_an_empty_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Branches that create NEWS.md on a base that has none are the first to give it one."""
        repo = new_repo(tmp_path, monkeypatch, {"README.md": "r\n"})
        push_task_branch(repo, "claude/n", {"NEWS.md": _news("N 2024 n.")}, "Add NEWS.md")
        wt = consolidate(repo, ["origin/claude/n"], "news")

        proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news")

        assert (proc.returncode, proc.stderr) == (0, ""), proc.stdout
        assert (wt / "NEWS.md").read_text() == _news("N 2024 n.")
        assert "# base bullets: 0   branch-added: 1" in proc.stdout

    def test_a_base_path_that_cannot_be_read_stops_the_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A directory where the file should be is a read failure, not an empty base."""
        repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": _news("A 2000 a."), "d/x": "x\n"})
        push_task_branch(repo, "claude/n", {"NEWS.md": _news("N 2024 n.", "A 2000 a.")}, "Add N")
        wt = consolidate(repo, ["origin/claude/n"], "news")
        before = (wt / "NEWS.md").read_text()

        proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "news", "--file", "d")

        assert proc.returncode == 2, proc.stdout
        assert "cannot read origin/main:d; refusing to rewrite" in proc.stderr
        assert (wt / "NEWS.md").read_text() == before


def test_a_fold_in_round_keeps_the_bullets_the_consolidation_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late branch cut from main, merged into a consolidation whose NEWS.md
    already has claude/a's and claude/b's bullets: -X theirs takes main's
    development-version block plus the late bullet. With the consolidation's
    tip as the base, the union puts the late bullet on the consolidation's
    copy and loses none of it."""
    repo = new_repo(tmp_path, monkeypatch, {"NEWS.md": BASE_NEWS})

    def news_with(bullet: str) -> str:
        return BASE_NEWS.replace("\n\n", f"\n\n{bullet}\n\n", 1)

    for name in ("a", "b", "late"):
        push_task_branch(
            repo, f"claude/{name}", {"NEWS.md": news_with(f"- Add {name} 2020 x model.")}, name
        )
    wt = consolidate(repo, ["origin/claude/a", "origin/claude/b"], "fold")
    first = run_helper("union_merge_news.py", "--repo", repo, "--branch", "fold")
    assert first.returncode == 0, first.stdout + first.stderr
    git(wt, "commit", "-qam", "Union-merge NEWS.md")
    consolidated = (wt / "NEWS.md").read_text()
    assert "- Add a 2020 x model." in consolidated and "- Add b 2020 x model." in consolidated
    tip = git(wt, "rev-parse", "HEAD").strip()
    git(wt, "merge", "-q", "--no-ff", "--no-edit", "-X", "theirs", "origin/claude/late")
    assert (wt / "NEWS.md").read_text() == news_with("- Add late 2020 x model."), (
        "the fixture did not reproduce the loss"
    )
    proc = run_helper("union_merge_news.py", "--repo", repo, "--branch", "fold", "--base", tip)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (wt / "NEWS.md").read_text() == consolidated.replace(
        "# development version\n", "# development version\n\n- Add late 2020 x model.\n", 1
    )


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        (
            "# development version\n\n- Add Base 2000 x.\n- Add Old 1999 y.\n",
            "# development version\n\n- Add A 2020 a.\n- Add B 2021 b.\n- Add Base 2000 x.\n"
            "- Add Old 1999 y.\n",
        ),
        (
            "# development version\n- Add Base 2000 x.\n\n- Add Old 1999 y.\n",
            "# development version\n- Add A 2020 a.\n\n- Add B 2021 b.\n\n- Add Base 2000 x.\n\n"
            "- Add Old 1999 y.\n",
        ),
        (
            "# development version\n\n# pkg 0.3.0\n\n- Add Old 1999 y.\n",
            "# development version\n\n- Add A 2020 a.\n\n- Add B 2021 b.\n\n# pkg 0.3.0\n\n"
            "- Add Old 1999 y.\n",
        ),
    ],
    ids=["adjacent-bullets", "blank-separated-from-the-heading", "no-bullet-yet"],
)
def test_the_new_bullets_are_spaced_as_the_file_spaces_its_bullets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str, expected: str
) -> None:
    """Each new bullet goes before the section's first bullet, with the
    separator the file puts between neighbouring bullets: none, or a blank
    line. A section with no bullet yet gets them after its heading."""

    def with_bullet(bullet: str) -> str:
        return base.replace("# development version\n", f"# development version\n{bullet}\n", 1)

    proc, wt = _run_two(
        tmp_path,
        monkeypatch,
        base,
        ("a", with_bullet("- Add A 2020 a.")),
        ("b", with_bullet("- Add B 2021 b.")),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (wt / "NEWS.md").read_text() == expected
