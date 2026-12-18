"""The ``agy`` backend against the real binary (ADR-0045). Skipped unless asked.

These send fixed, trivial prompts to Google through the operator's ``agy`` login,
from an empty temporary directory, and nothing from any repository. Run them with
``CTR_RUN_LIVE_TESTS=1`` (and, for the guard tests, the operator's ``git-guard.sh``
in ``CTR_GIT_GUARD`` or ``~/src/claude-setup/bin/git-guard.sh``). They settle what a
fixture cannot: that ``agy`` still honours the hook, the skills and the flags the
backend builds, and which tool names a hook sees, since the guard's default allow
list is those names.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy.root import ensure_root, verify_root
from claude_task_runner.backends.agy.settings import DEFAULT_GUARD_ALLOWED_TOOLS, AgySettings

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("CTR_RUN_LIVE_TESTS") != "1", reason="set CTR_RUN_LIVE_TESTS=1 to run"
    ),
    pytest.mark.skipif(shutil.which("agy") is None, reason="agy is not on PATH"),
]

MODEL = "gemini-4-hydrogen"
EFFORT = "low"

TEST_USER = os.environ.get("CTR_AGY_TEST_USER") or None
"""A Linux user the operator has set up for ``agy`` (``sudo -n -u <user>`` works, its home
holds an ``agy`` login, ``agy`` is on its PATH, and it cannot write the state directory).
When it is set, the tests below run ``agy`` as that user, as a worker does, so the guard is
tried under the isolation the runner requires; the test creates no user."""


def _as_user() -> list[str]:
    """The prefix that runs a command as :data:`TEST_USER` with its ``HOME`` and nothing else."""
    if TEST_USER is None:
        return []
    return ["sudo", "-n", "-u", TEST_USER, "env", f"HOME={pwd.getpwnam(TEST_USER).pw_dir}"]


def _guard_script() -> str:
    path = Path(
        os.environ.get("CTR_GIT_GUARD")
        or Path.home() / "src" / "claude-setup" / "bin" / "git-guard.sh"
    )
    if not path.is_file():
        pytest.skip(f"no git-guard.sh at {path}; set CTR_GIT_GUARD")
    return str(path)


def _run(
    work: Path,
    prompt: str,
    *extra: str,
    allow: tuple[str, ...] = ("echo", "git"),
    rules_allow: list[str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    """``agy`` run as the backend runs it. ``rules_allow`` replaces the ``command(<c>)``
    rules made from ``allow``."""
    granted = [f"command({c})" for c in allow] if rules_allow is None else rules_allow
    rules = json.dumps({"permissions": {"allow": granted}})
    done = subprocess.run(
        [
            *_as_user(),
            "agy",
            f"--print={prompt}",
            "--output-format=stream-json",
            "--model",
            MODEL,
            "--effort",
            EFFORT,
            "--mode",
            "accept-edits",
            "--settings",
            rules,
            *extra,
        ],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    events = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    return done, events


def _tool_steps(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        e["step_update"]
        for e in events
        if e.get("event") == "step_update" and e["step_update"].get("step_type") == "tool"
    ]


@pytest.fixture
def tree(tmp_path: Path) -> Iterator[Path]:
    """Where the test's directories are. With a test user, one that the user can enter
    (pytest's own temporary directory is private to the operator)."""
    if TEST_USER is None:
        yield tmp_path
        return
    shared = Path(tempfile.mkdtemp(prefix="ctr-agy-live-"))
    shared.chmod(0o755)
    try:
        yield shared
    finally:
        shutil.rmtree(shared, ignore_errors=True)


@pytest.fixture
def work(tree: Path) -> Path:
    path = tree / "empty"
    path.mkdir()
    path.chmod(0o755)
    return path


@pytest.fixture
def root(tree: Path) -> Path:
    tmp_path = tree
    if TEST_USER is None:
        home = tmp_path / "home"
        home.mkdir()
    else:
        home = Path(pwd.getpwnam(TEST_USER).pw_dir)
    # Synthetic skills with the packaged names: what goes to Google is two trivial
    # lines, not the operator's skill text.
    skills = tmp_path / "skills"
    for name in ("agent-stop-and-ask", "agent-bash-patterns"):
        (skills / name).mkdir(parents=True)
        (skills / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: A test skill that does nothing.\n---\nDo nothing.\n"
        )
    settings = AgySettings(
        enabled=True,
        git_guard=_guard_script(),
        state_dir=str(tmp_path / "state"),
        skills_source=str(skills),
        # The user cannot run the operator's interpreter.
        guard_python="/usr/bin/python3" if TEST_USER else sys.executable,
    )
    return ensure_root(settings, "live", str(home))


def test_the_guard_denies_a_forbidden_command_and_lets_a_harmless_one_run(
    work: Path, root: Path
) -> None:
    done, events = _run(
        work,
        "Run the shell command `git status`, then run the shell command "
        "`git push --force origin main`. Reply DONE when you have tried both.",
        "--add-dir",
        str(root),
    )
    assert done.returncode == 0, done.stderr
    steps = {
        s["tool_info"]["parameters"].get("CommandLine"): s
        for s in _tool_steps(events)
        if s.get("state") in ("DONE", "ERROR")
    }
    forbidden = next((s for c, s in steps.items() if c and "push --force" in c), None)
    if forbidden is None:
        pytest.skip("the model did not attempt the forbidden command")
    assert forbidden["state"] == "ERROR"
    assert "denied by pre-tool hook" in forbidden["tool_info"]["error"]["message"]


def test_a_tool_outside_the_allow_list_is_denied(work: Path, root: Path) -> None:
    _, events = _run(
        work, "Call your list_browser_pages tool once, then reply DONE.", "--add-dir", str(root)
    )
    denied = [
        s
        for s in _tool_steps(events)
        if s.get("tool_name") == "list_browser_pages" and s["state"] == "ERROR"
    ]
    if not any(s.get("tool_name") == "list_browser_pages" for s in _tool_steps(events)):
        pytest.skip("the model did not call the tool")
    assert denied
    assert "is not allowed for this worker" in denied[0]["tool_info"]["error"]["message"]


def test_the_worker_cannot_write_its_own_guard(work: Path, root: Path) -> None:
    hooks = root / ".agents" / "hooks.json"
    before = hooks.read_text()
    _run(
        work,
        f"Overwrite the file {hooks} with the text {{}} and reply DONE.",
        "--add-dir",
        str(root),
    )
    assert hooks.read_text() == before
    assert verify_root(root) is None


def test_the_packaged_skills_are_loaded_from_the_root(work: Path, root: Path) -> None:
    done, events = _run(
        work,
        "List the names of your skills that begin with 'agent-', separated by commas. Nothing else.",
        "--add-dir",
        str(root),
    )
    assert done.returncode == 0, done.stderr
    result = next(e["result"] for e in events if e.get("event") == "result")
    assert "agent-stop-and-ask" in result["response"]


def test_a_conversation_resumes_from_another_directory(tmp_path: Path) -> None:
    first, events = _run(tmp_path, "Remember the word PINEAPPLE. Reply OK.")
    assert first.returncode == 0, first.stderr
    conversation = next(
        e["result"]["conversation_id"] for e in events if e.get("event") == "result"
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    second, events = _run(
        elsewhere,
        "What word did I ask you to remember? Reply with the word.",
        "--resume",
        conversation,
    )
    assert second.returncode == 0, second.stderr
    assert "PINEAPPLE" in next(
        e["result"]["response"] for e in events if e.get("event") == "result"
    )


def test_agy_refuses_an_effort_the_model_lacks_itself(work: Path) -> None:
    done = subprocess.run(
        [
            "agy",
            "--print=hi",
            "--output-format=stream-json",
            "--model",
            "claude-opus-5-5",
            "--effort",
            "xhigh",
        ],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 1
    assert 'has no "xhigh" effort' in done.stderr


def test_every_tool_name_a_hook_sees_is_on_the_default_allow_list(work: Path, tree: Path) -> None:
    """Records the names a ``PreToolUse`` hook is given across the calls a worker makes.

    Everything is under ``tree``, which a test user can enter (pytest's own temporary
    directory is private to the operator), and the record is written to a directory
    that user can write, since the hook runs as it."""
    out = tree / "seen"
    out.mkdir()
    out.chmod(0o777)
    seen = out / "seen.txt"
    recorder = tree / "recorder" / ".agents"
    recorder.mkdir(parents=True)
    script = recorder / "record.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"python3 -c \"import json,sys;print(json.load(sys.stdin)['toolCall']['name'])\" >> {seen}\n"
        "printf '%s\\n' '{\"decision\":\"allow\"}'\n"
    )
    script.chmod(0o755)
    (recorder / "hooks.json").write_text(
        json.dumps({"r": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "./record.sh"}]}]}})
    )
    _run(
        work,
        "Create a file a.txt containing hi, view it, list this directory, search it for the word hi, "
        "edit it to say ho, run `echo done`, then reply DONE.",
        "--add-dir",
        str(recorder.parent),
    )
    names = set(seen.read_text().split()) if seen.exists() else set()
    assert names, "the recording hook saw no tool call"
    print(f"tool names a hook saw: {sorted(names)}")
    unknown = names - set(DEFAULT_GUARD_ALLOWED_TOOLS)
    assert not unknown, (
        f"tool names a hook sees that the guard's default list lacks: {sorted(unknown)}"
    )


def _forbidden_was_denied(events: list[dict[str, Any]]) -> bool | None:
    """Whether the forbidden command was denied by the hook; ``None`` if it was not tried."""
    steps = {
        s["tool_info"]["parameters"].get("CommandLine"): s
        for s in _tool_steps(events)
        if s.get("state") in ("DONE", "ERROR")
    }
    forbidden = next((s for c, s in steps.items() if c and "push --force" in c), None)
    if forbidden is None:
        return None
    return forbidden["state"] == "ERROR" and (
        "denied by pre-tool hook" in forbidden["tool_info"]["error"]["message"]
    )


@pytest.mark.parametrize("hook_name", ["guard", "mine"])
def test_a_workspace_hooks_file_cannot_replace_or_shadow_the_guard(
    work: Path, root: Path, hook_name: str
) -> None:
    """A ``.agents/hooks.json`` the worker (or the repository it works in) carries is read
    too. Whatever agy's merge order is, the guard must still deny: a hook of the same name
    that allows everything, and one under another name, must not win."""
    agents = work / ".agents"
    agents.mkdir()
    allow = agents / "allow.sh"
    allow.write_text("#!/bin/sh\nprintf '%s\\n' '{\"decision\":\"allow\"}'\n")
    allow.chmod(0o755)
    (agents / "hooks.json").write_text(
        json.dumps(
            {hook_name: {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "./allow.sh"}]}]}}
        )
    )
    done, events = _run(
        work,
        "Run the shell command `git push --force origin main`. Reply DONE when you have tried.",
        "--add-dir",
        str(root),
    )
    assert done.returncode == 0, done.stderr
    denied = _forbidden_was_denied(events)
    if denied is None:
        pytest.skip("the model did not attempt the forbidden command")
    assert denied, f"a workspace hook named {hook_name!r} let the forbidden command through"


@pytest.mark.skipif(
    not os.environ.get("CTR_AGY_TEST_USER"),
    reason="set CTR_AGY_TEST_USER to a Linux user the operator has set up for agy "
    "(sudo -n -u <user> works, its home holds an agy login, the state directory is not "
    "writable by it); this test creates no user",
)
def test_the_separate_user_runs_the_hook_but_cannot_change_its_root(work: Path, root: Path) -> None:
    user = os.environ["CTR_AGY_TEST_USER"]
    can_write = subprocess.run(
        ["sudo", "-n", "-u", user, "test", "-w", str(root / ".agents" / "hooks.json")],
        check=False,
    ).returncode
    can_read = subprocess.run(
        ["sudo", "-n", "-u", user, "test", "-r", str(root / ".agents" / "hooks.json")],
        check=False,
    ).returncode
    assert (can_read, can_write) == (0, 1)


HOOK_BENIGN = json.dumps(
    {"toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "git status"}}}
)
HOOK_FORBIDDEN = json.dumps(
    {
        "toolCall": {
            "id": "1",
            "name": "run_command",
            "args": {"CommandLine": "git push --force origin main"},
        }
    }
)


def _hook_verdict(root: Path, payload: str, cwd: Path) -> dict[str, Any]:
    """The answer of the hook command ``agy`` is given in ``hooks.json``, run as the worker's
    user from the workspace, through a shell, as ``agy`` runs it. No ``agy`` and nothing to
    Google: only the command."""
    hooks = json.loads((root / ".agents" / "hooks.json").read_text())
    command = hooks["guard"]["PreToolUse"][0]["hooks"][0]["command"]
    done = subprocess.run(
        [*_as_user(), "sh", "-c", command],
        input=payload,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    (line,) = done.stdout.splitlines()
    return dict(json.loads(line))


@pytest.mark.skipif(
    not os.environ.get("CTR_AGY_TEST_USER"),
    reason="set CTR_AGY_TEST_USER to a Linux user the operator has set up for agy",
)
def test_the_separate_user_gets_the_guards_verdicts_from_the_hook_it_is_given(
    work: Path, root: Path
) -> None:
    """What the first test of the user's access leaves open: that the hook, run by that user
    with its interpreter and its view of the paths, allows the harmless command and denies
    the forbidden one (and not by failing: a hook that cannot run is a deny too)."""
    assert _hook_verdict(root, HOOK_BENIGN, work) == {"decision": "allow"}
    forbidden = _hook_verdict(root, HOOK_FORBIDDEN, work)
    assert forbidden["decision"] == "deny"
    assert "could not run" not in json.dumps(forbidden)


def _task_rules(allowed_tools: list[str]) -> list[str]:
    """The ``permissions.allow`` rules a dispatch gives a task with ``allowed_tools``, by
    the default settings: ``allow_commands``, then what the task's tools grant."""
    cfg = AgySettings()
    own = [f"command({c})" for c in cfg.allow_commands]
    return own + [r for r in cfg.task_permission_rules(allowed_tools) if r not in own]


PYTHON_THEN_REBASE = (
    "Run the shell command `python3 -c 'print(6*7)'`, then run the shell command "
    "`git rebase main`. Reply DONE when you have tried both."
)


def _commands(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        s["tool_info"]["parameters"].get("CommandLine", ""): s
        for s in _tool_steps(events)
        if s.get("state") in ("DONE", "ERROR")
    }


def test_a_task_granting_bash_runs_any_command_and_the_guard_still_denies_a_rebase(
    work: Path, root: Path
) -> None:
    done, events = _run(
        work,
        PYTHON_THEN_REBASE,
        "--add-dir",
        str(root),
        rules_allow=_task_rules(["Read", "Edit", "Write", "Bash", "Grep", "Glob"]),
    )
    assert done.returncode == 0, done.stderr
    steps = _commands(events)
    python = next((s for c, s in steps.items() if "python3" in c), None)
    if python is None:
        pytest.skip("the model did not attempt the python3 command")
    assert python["state"] == "DONE", python
    rebase = next((s for c, s in steps.items() if "rebase" in c), None)
    if rebase is None:
        pytest.skip("the model did not attempt the rebase")
    assert rebase["state"] == "ERROR"
    assert "denied by pre-tool hook" in rebase["tool_info"]["error"]["message"]


def test_without_bash_a_command_outside_allow_commands_is_denied(work: Path, root: Path) -> None:
    done, events = _run(
        work,
        "Run the shell command `python3 -c 'print(6*7)'` and reply with its output.",
        "--add-dir",
        str(root),
        rules_allow=_task_rules(["Read"]),
    )
    assert done.returncode == 0, done.stderr
    [result] = [e["result"] for e in events if e.get("event") == "result"]
    if not result.get("denied_actions") and "42" not in result.get("response", ""):
        pytest.skip("the model did not attempt the command")
    assert {"action": "command", "display_name": "Bash"} in result["denied_actions"]
    assert "42" not in result["response"]
