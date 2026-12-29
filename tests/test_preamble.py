"""The dispatch preamble.

What these pin: enabling the feature is the ONLY thing that may alter a
dispatched prompt, it alters FRESH only, and the built-in text stays
queue-agnostic so every queue can use it unchanged.
"""

from __future__ import annotations

import pytest

from claude_task_runner.config.schema import DispatchSettings
from claude_task_runner.runner.preamble import (
    REFRESH_BRANCH,
    WORKER_PREAMBLE,
    apply_preamble,
    resume_preamble,
    worker_preamble,
)


def test_disabled_by_default() -> None:
    """Off by default: an existing queue's prompts do not change on upgrade."""
    assert worker_preamble(DispatchSettings()) is None


def test_enabled_returns_builtin() -> None:
    assert worker_preamble(DispatchSettings(worker_preamble=True)) == WORKER_PREAMBLE


def test_text_override_replaces_builtin() -> None:
    settings = DispatchSettings(worker_preamble=True, worker_preamble_text="CUSTOM")
    assert worker_preamble(settings) == "CUSTOM"


def test_override_ignored_while_disabled() -> None:
    """The bool is the switch; text alone must not turn it on."""
    settings = DispatchSettings(worker_preamble_text="CUSTOM")
    assert worker_preamble(settings) is None


@pytest.mark.parametrize("blank", [None, "", "   ", "\n\n"])
def test_blank_preamble_leaves_prompt_identical(blank: str | None) -> None:
    """Byte-identical, not merely equal-after-strip."""
    assert apply_preamble("do the thing", blank) == "do the thing"


def test_apply_prepends_with_blank_line() -> None:
    assert apply_preamble("TASK", "RULES") == "RULES\n\nTASK"


def test_apply_normalises_trailing_whitespace_once() -> None:
    """The built-in ends in a newline; the join must not stack blank lines."""
    assert apply_preamble("TASK", "RULES\n\n\n") == "RULES\n\nTASK"


def test_prompt_body_is_preserved_verbatim() -> None:
    prompt = "line1\n\n  indented\ttab\n"
    assert apply_preamble(prompt, "R").endswith(prompt)


def test_builtin_is_queue_agnostic() -> None:
    """The block must name no repository, path, language or domain, or it
    stops being correct for the next queue that enables it."""
    lowered = WORKER_PREAMBLE.lower()
    for leak in (
        "nlmixr2",
        "pharmacometric",
        "vignette",
        "/home/",
        "rscript",
        "modeldb",
        "poppk",
    ):
        assert leak not in lowered, f"preamble leaked queue-specific token {leak!r}"


def test_builtin_keeps_shell_braces() -> None:
    """The block is an f-string: a brace left undoubled would be lost or raise."""
    assert "{{" not in WORKER_PREAMBLE
    assert 'git log "origin/${BRANCH}..HEAD"' in WORKER_PREAMBLE
    assert '|| { echo "detached HEAD: no branch to verify"; exit 1; }' in WORKER_PREAMBLE


def test_a_restarted_task_merges_the_default_branch() -> None:
    """Fresh and resumed sessions both get the block, after the clean-tree check
    that must come first, and it merges rather than rebases."""
    assert REFRESH_BRANCH in WORKER_PREAMBLE
    assert WORKER_PREAMBLE.index("git status -s") < WORKER_PREAMBLE.index(REFRESH_BRANCH)
    assert resume_preamble(DispatchSettings(worker_preamble=True)) == REFRESH_BRANCH
    fetch, head, merge = (
        REFRESH_BRANCH.index(command)
        for command in (
            "git fetch origin",
            "git remote set-head origin --auto",
            "git merge --no-edit origin/HEAD",
        )
    )
    assert fetch < head < merge
    assert "never rebase" in REFRESH_BRANCH


def test_a_deleted_file_is_not_restored() -> None:
    """A worker whose branch changed a file the default branch deleted must not
    put it back: "keep both" cannot resolve a modify/delete, and restoring it
    undoes the replacement on a branch that still passes its own checks."""
    lowered = REFRESH_BRANCH.lower()
    assert "was deleted on the default branch" in lowered
    assert "do not restore it" in lowered
    assert "git rm" in REFRESH_BRANCH
    # The general rule must not be the last word on a conflict, or a worker
    # that reads only the first case resolves a deletion by keeping the file.
    assert REFRESH_BRANCH.index("keep both your work") < REFRESH_BRANCH.index("Do not restore it")


def test_resume_preamble_follows_the_switch_not_the_text() -> None:
    assert resume_preamble(DispatchSettings()) is None
    assert resume_preamble(DispatchSettings(worker_preamble_text="CUSTOM")) is None
    custom = DispatchSettings(worker_preamble=True, worker_preamble_text="CUSTOM")
    assert resume_preamble(custom) == REFRESH_BRANCH


def test_builtin_covers_the_three_things_a_worker_cannot_infer() -> None:
    """Regression guard for the content, not its wording: the worktree
    already exists, a prior attempt may have left work, and a wait loop
    gets the task killed."""
    lowered = WORKER_PREAMBLE.lower()
    text = WORKER_PREAMBLE
    assert "git branch --show-current" in lowered
    assert "git status -s" in lowered
    assert "git restore . && git clean -fd" in lowered
    assert "agent-bash-patterns" in lowered
    assert "never push to the default branch" in lowered
    # The push gate is only a gate if it reads the remote: a check against the
    # local origin/<branch> ref passes for a push that never landed. Assert the
    # command, not the word -- "ls-remote" alone also matches the prose about it.
    assert 'git ls-remote origin "refs/heads/${BRANCH}"' in text
    assert "only as fresh as your last fetch" in lowered
    # An unset BRANCH makes the range vacuous and the gate silently green.
    assert 'test "$BRANCH" != HEAD' in text
