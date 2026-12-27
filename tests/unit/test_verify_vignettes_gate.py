"""``verify_vignettes_parallel.R``: its arguments, and how it reads what the workers recorded.

The gate is the merge skill's last check before a push, and it must fail when it cannot say a
vignette rendered. These tests run the script under a real ``Rscript``; CI does not install R, so
they skip there (``test_merge_skill_scripts.py`` covers the callers with stand-ins).

The workers need the package under test and rxode2, which a test cannot supply, so the
rendering itself is not run here: the argument handling runs through the real script, and the
reading of the records through the functions the script marks off for it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ._merge_skill_repo import SKILL_DIR

SCRIPT = SKILL_DIR / "verify_vignettes_parallel.R"
RSCRIPT = shutil.which("Rscript")


def _has_r_packages() -> bool:
    if RSCRIPT is None:
        return False
    probe = subprocess.run(
        [RSCRIPT, "-e", "quit(status = !all(sapply(c('callr', 'jsonlite'), requireNamespace)))"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(
    not _has_r_packages(), reason="Rscript with callr and jsonlite is not installed"
)


def _gate(*args: str | Path) -> subprocess.CompletedProcess[str]:
    assert RSCRIPT is not None
    return subprocess.run(
        [RSCRIPT, str(SCRIPT), *map(str, args)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


class TestArgumentsAreCheckedBeforeAnythingRuns:
    """A bad argument is exit 2, which the caller reads as a setup problem; R's own error exit
    is 1, which it reads as a vignette that failed."""

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (["--jobs"], "missing value for --jobs"),
            (["--jobs", "--offline"], "missing value for --jobs"),
            (["--jobs", "2", "--jobs", "4"], "--jobs is given more than once"),
            (["--offline", "--offline"], "--offline is given more than once"),
            (["--jobs", "abc"], "--jobs needs a whole number of at least 1, not 'abc'"),
            (["--jobs", "0"], "--jobs needs a whole number of at least 1, not '0'"),
            (["--jobs", "2.5"], "--jobs needs a whole number of at least 1, not '2.5'"),
            (["--timeout", "0"], "--timeout needs a whole number of at least 1, not '0'"),
            (["--rx-threads", "-1"], "--rx-threads needs a whole number of at least 0, not '-1'"),
            (["--log", "x.log"], "unknown argument --log"),
            (["--full-libs"], "unknown argument --full-libs"),
            (["positional"], "unknown argument positional"),
        ],
    )
    def test_a_malformed_argument_is_a_usage_error(
        self, tmp_path: Path, args: list[str], message: str
    ) -> None:
        proc = _gate("--worktree", tmp_path, *args)
        assert (proc.returncode, proc.stdout) == (2, f"{message}\n"), proc.stderr

    def test_a_worktree_that_is_no_directory_is_a_usage_error(self, tmp_path: Path) -> None:
        proc = _gate("--worktree", tmp_path / "nope")
        assert (proc.returncode, proc.stdout) == (
            2,
            f"--worktree {tmp_path / 'nope'} is not a directory\n",
        )

    def test_a_results_file_that_cannot_be_written_stops_the_gate_at_once(
        self, tmp_path: Path
    ) -> None:
        results = tmp_path / "no-such-dir" / "results.jsonl"
        proc = _gate("--worktree", tmp_path, "--results", results)
        assert (proc.returncode, proc.stdout) == (2, f"--results {results} cannot be written\n")

    def test_a_run_that_renders_nothing_leaves_no_results_file_and_no_stale_one(
        self, tmp_path: Path
    ) -> None:
        """A worktree with no vignettes ends the run at once: an earlier run's records are not
        left in a file for the caller to read as this run's."""
        results = tmp_path / "results.jsonl"
        results.write_text('{"ok":true,"file":"old.Rmd","secs":1}\n')
        proc = _gate("--worktree", tmp_path, "--results", results, "--skip-install", "--offline")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "no vignettes found" in proc.stdout
        assert not results.exists()

    def test_a_relative_results_path_means_the_callers_directory(self, tmp_path: Path) -> None:
        """The gate changes into the worktree and its workers append records from there, so a
        relative path must be made absolute first. Two vignettes whose workers cannot load the
        package under test fail, and the gate exits 1 with both records in the caller's
        directory and none in the worktree."""
        worktree = tmp_path / "wt"
        (worktree / "vignettes" / "articles").mkdir(parents=True)
        (worktree / "DESCRIPTION").write_text("Package: demo\nVersion: 0.1\n")
        for name in ("a", "b"):
            (worktree / "vignettes" / "articles" / f"{name}.Rmd").write_text(
                f"---\ntitle: {name}\n---\nhello\n"
            )
        assert RSCRIPT is not None
        proc = subprocess.run(
            [
                RSCRIPT,
                str(SCRIPT),
                "--worktree",
                str(worktree),
                "--results",
                "out.jsonl",
                "--skip-install",
                "--full-lib",
                "--offline",
                "--jobs",
                "2",
                "--timeout",
                "120",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "SUMMARY: 0 ok / 2 failed / 2 total" in proc.stdout
        records = [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()]
        assert sorted(r["file"] for r in records) == ["a.Rmd", "b.Rmd"]
        assert not (worktree / "out.jsonl").exists()


def _results_block() -> str:
    text = SCRIPT.read_text()
    start = text.index("# <gate-results")
    end = text.index("# gate-results>")
    return text[start:end]


def _read(tmp_path: Path, lines: list[str], expected: list[str]) -> dict[str, object]:
    """What the script's reading functions make of ``lines``, as JSON from a real R."""
    assert RSCRIPT is not None
    results = tmp_path / "results.jsonl"
    results.write_text("".join(f"{line}\n" for line in lines))
    program = tmp_path / "read.R"
    program.write_text(
        "suppressPackageStartupMessages(library(jsonlite))\n"
        + _results_block()
        + f"res <- read_results({json.dumps(str(results))})\n"
        + f"expected <- c({', '.join(json.dumps(name) for name in expected)})\n"
        + "cat(toJSON(list(\n"
        + "  ok = vapply(res, function(x) isTRUE(x$ok), logical(1L)),\n"
        + "  file = vapply(res, function(x) if (is.null(x$file) || is.na(x$file)) '' else x$file, ''),\n"
        + "  msg = vapply(res, function(x) if (is.null(x$msg)) '' else x$msg, ''),\n"
        + "  unrecorded = unrecorded(res, expected)\n"
        + "), auto_unbox = FALSE))\n"
    )
    proc = subprocess.run(
        [RSCRIPT, str(program)], capture_output=True, text=True, timeout=120, check=False
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)  # type: ignore[no-any-return]


class TestTheRecordsTheWorkersLeft:
    OK_A = '{"ok":true,"file":"a.Rmd","secs":1.5}'
    OK_B = '{"ok":true,"file":"b.Rmd","secs":2}'

    def test_a_message_with_braces_back_to_back_is_one_record(self, tmp_path: Path) -> None:
        """LaTeX and templates carry ``}{``; splitting every line there made the whole report
        unreadable, just when a vignette had failed."""
        failed = json.dumps({"ok": False, "msg": "Error: \\frac{1}{2} bad {x}{y}", "file": "c.Rmd"})
        got = _read(tmp_path, [self.OK_A, failed], ["a.Rmd", "c.Rmd"])
        assert got == {
            "ok": [True, False],
            "file": ["a.Rmd", "c.Rmd"],
            "msg": ["", "Error: \\frac{1}{2} bad {x}{y}"],
            "unrecorded": [],
        }

    def test_two_records_run_together_by_a_torn_append_are_two_records(
        self, tmp_path: Path
    ) -> None:
        got = _read(tmp_path, [self.OK_A + self.OK_B], ["a.Rmd", "b.Rmd"])
        assert got == {
            "ok": [True, True],
            "file": ["a.Rmd", "b.Rmd"],
            "msg": ["", ""],
            "unrecorded": [],
        }

    def test_a_line_that_is_no_record_is_a_failure_not_a_crash(self, tmp_path: Path) -> None:
        got = _read(tmp_path, [self.OK_A, "Killed"], ["a.Rmd"])
        assert got == {
            "ok": [True, False],
            "file": ["a.Rmd", ""],
            "msg": ["", "unreadable record: Killed"],
            "unrecorded": [],
        }

    def test_a_vignette_with_no_record_is_named(self, tmp_path: Path) -> None:
        got = _read(tmp_path, [self.OK_A, self.OK_B], ["a.Rmd", "b.Rmd", "c.Rmd"])
        assert got["unrecorded"] == ["c.Rmd"]

    def test_an_empty_results_file_leaves_every_vignette_unrecorded(self, tmp_path: Path) -> None:
        got = _read(tmp_path, [], ["a.Rmd", "b.Rmd"])
        assert got == {"ok": [], "file": [], "msg": [], "unrecorded": ["a.Rmd", "b.Rmd"]}

    def test_a_record_for_a_vignette_the_run_did_not_ask_for_is_no_gap(
        self, tmp_path: Path
    ) -> None:
        got = _read(tmp_path, [self.OK_A, self.OK_B], ["a.Rmd"])
        assert got["unrecorded"] == []


def _worker_post_render_block() -> str:
    text = SCRIPT.read_text()
    start = text.index("# <worker-post-render")
    end = text.index("# worker-post-render>")
    return text[start:end]


def test_gate_reader_is_resolved_before_the_render() -> None:
    """``.solveFailureGateFired`` is looked up while the worker still owns globalenv().

    The render evaluates the article in ``globalenv()``, so a top-level ``get <- function(...)``
    in the article -- fourteen of nlmixr2lib's articles define one -- shadows a bare ``get()``
    called afterwards. Every such article then failed with "unused argument (envir = ns)"
    instead of its real result.
    """
    text = SCRIPT.read_text()
    assert text.index('get(".solveFailureGateFired"') < text.index("rmarkdown::render(")


def test_worker_post_render_calls_name_their_package() -> None:
    """Nothing after the render resolves a function by bare name.

    A bare call there reaches whatever the article defined. The block is small and fixed, so
    the cheap guard is to require that every call in it is qualified.
    """
    shadowable = ("get", "length", "is.null", "identical", "paste0", "list", "character")
    block = _worker_post_render_block()
    body = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))
    for name in shadowable:
        bare = re.findall(rf"(?<![\w.:]){re.escape(name)}\s*\(", body)
        assert not bare, f"{name}() is called without base:: after the render"
