"""The ``PreToolUse`` hook that holds an ``agy`` worker to the operator's git rules (ADR-0045).

``agy`` runs this for every tool call of a worker, from a ``hooks.json`` in a
per-account root the runner builds and passes with ``--add-dir``
(:mod:`claude_task_runner.backends.agy.root`). The root holds a **copy** of this file
and of the operator's ``git-guard.sh``, owned by the operator and read-only, so what
the hook runs is not the runner's source tree and not anything the worker's user can
write. It is run as ``python -I <root>/.agents/guard.py <root>/.agents/guard.json``.

This file therefore uses only the standard library, and nothing from the runner. It
reads the hook payload on stdin and prints one decision, ``{"decision": "allow"}`` or
``{"decision": "deny", "reason": ...}``; ``agy`` blocks the call on a deny.

The guard is an adapter and holds no git rules. For a shell command it runs the
operator's ``git-guard.sh --headless`` on the payload that script already reads,
``{"tool_name": "Bash", "tool_input": {"command": ...}}``. It prints exactly one line,
``{"verdict": "allow"}`` or ``{"verdict": "deny", "reason": ...}``, and anything else
is a deny. The rules stay in one place.

What this adds around them is a gate with three properties:

* **It denies by default.** Only the tools named in the config are allowed, so a tool
  ``agy`` adds later (a browser, an MCP call, a subagent, a scheduler) is refused until
  the operator adds it.
* **It fails closed.** ``agy`` runs a hook that cannot start, times out or prints
  invalid JSON as if it said nothing, which lets the call through. This module prints a
  deny on any error of its own, and the hook command the root writes prints one when
  this module cannot run at all.
* **It looks after itself, in depth.** A write to the root, to the state directory or to
  ``agy``'s own configuration, a ``hooks.json`` written anywhere, and a shell command
  that names any of them (through ``~``, ``$HOME``, ``..``, a glob or quote-splitting)
  is denied; the read tools may read only the workspace, the directories added to it
  and the configured read roots.

That is the *defence in depth*, not the barrier. A hook that denies a ``cat`` of a file
cannot stop ``python -c "open(...)"``, and a text match on a command line cannot know
what a script it runs will do. The barrier is that the worker runs as its own Linux
user (:func:`claude_task_runner.backends.agy.root.ensure_root`): the root and the state
directory are owned by the operator and not writable by that user, which cannot read
the operator's home. The guard stops a model from running the forbidden git commands
and from the obvious ways round it; it is not isolation from a hostile agent.

It prints ``allow`` explicitly for what it passes: ``agy`` reads ``{}`` as a deny, and
an ``allow`` does not widen the worker's ``permissions.allow`` rules (both verified
against ``agy`` 1.5.29).
"""

from __future__ import annotations

import dataclasses
import glob
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

HOOK_BUDGET_S = 15.0
"""The whole of one hook run: reading the payload, judging the command (glob expansion
included) and the operator's guard. ``agy`` ends a hook at the ``timeout`` the root
writes (:data:`root.HOOK_TIMEOUT_S`, 25 s) and lets the call through, so this stays well
under it: a call this module could not judge in time is denied by it, not allowed by
``agy``'s timeout."""

GIT_GUARD_TIMEOUT_S = 12.0
"""How long the operator's guard may take, within :data:`HOOK_BUDGET_S`; above the
limit ``git-guard.sh`` gives its own checks."""

GIT_GUARD_OWN_LIMIT_S = "8"
"""``GIT_GUARD_TIMEOUT_S`` for ``git-guard.sh``: it answers before this module gives up."""

WRITE_TOOLS = frozenset(
    {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "sed_file"}
)
"""Tools that change a file: a path they name must not be a protected one."""

READ_TOOL_SCHEMA: dict[str, dict[str, str]] = {
    "read_file": {"Path": "path"},
    "view_file": {"AbsolutePath": "path", "StartLine": "value", "EndLine": "value"},
    "list_dir": {"DirectoryPath": "path"},
    "find_by_name": {
        "SearchDirectory": "path",
        "Pattern": "value",
        "Extensions": "value",
        "Excludes": "value",
        "Type": "value",
        "MaxDepth": "value",
        "FullPath": "value",
    },
    "grep_search": {
        "SearchPath": "path",
        "Query": "value",
        "Includes": "value",
        "MatchPerLine": "value",
        "CaseInsensitive": "value",
        "IsRegex": "value",
    },
}
"""The tools that read, and for each the arguments it is known to take: ``path`` ones name
something on disk and must be in the workspace or a read root, ``value`` ones are not paths.
**An argument that is not listed is a deny**, so a tool or an argument that ``agy`` adds, or
one whose name this table has wrong, is refused instead of read past: the guard cannot
tell which argument holds a path. Only ``read_file(Path)`` has been seen in a hook payload;
the others are the names in ``agy``'s tool list with the arguments of Antigravity's published
tool definitions, unverified, and a mismatch costs a refused call, not a read."""

READ_TOOLS = frozenset(READ_TOOL_SCHEMA)
"""Tools that read."""

SHELL_TOOL = "run_command"
"""The tool whose command line the operator's guard judges."""

SELF_PROTECTION_MARKERS = (
    "hooks.json",
    ".gemini/config",
    ".agents/guard.json",
    ".agents/guard.py",
    ".agents/git-guard.sh",
)
"""A shell command naming one of these is refused: they are where ``agy`` keeps the hooks
it runs and where this guard keeps what it is. The guard's own files are named with their
directory, so a project of the worker's that has a ``guard.py`` of its own is not caught."""

PATH_KEY = re.compile(r"path|file|dir|cwd|folder|root|target", re.IGNORECASE)
"""Argument names that hold a path (``Path``, ``TargetFile``, ``SearchDirectory``, ``Cwd``)."""

GLOB_CHARS = re.compile(r"[*?\[{]")
GLOB_LIMIT = 2000
"""Most matches a glob in a command line is expanded to, so a pattern cannot cost time."""

DENY_ON_ERROR = json.dumps(
    {"decision": "deny", "reason": "the agy guard could not judge this tool call"}
)
"""What the hook command prints when this module cannot run (see ``root.py``)."""

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class OutOfTime(Exception):
    """The hook ran out of its budget (:data:`HOOK_BUDGET_S`) before it could judge."""


@dataclass(frozen=True)
class GuardConfig:
    """What the guard needs, written beside the hooks by :mod:`...agy.root`."""

    allowed_tools: frozenset[str]
    protected: tuple[str, ...]
    """Absolute paths no tool may write and no command may name: the state directory,
    which holds every root of every account, and ``agy``'s own ``.gemini``."""
    home: str = ""
    """The worker's home, which ``~`` and ``$HOME`` stand for in a path or a command."""
    read_roots: tuple[str, ...] = ()
    """Directories the read tools may read besides the workspace."""
    bash: str = "/bin/bash"
    git_guard: str = ""
    """The ``git-guard.sh`` to run. Empty is the one next to the config file, which is
    where the root keeps its copy."""
    timeout_s: float = GIT_GUARD_TIMEOUT_S
    hook_python: str = ""
    """The interpreter the hook command names. The guard does not use it; it is in the
    config so the content hash covers it."""

    def to_json(self) -> str:
        return json.dumps(
            {
                "allowed_tools": sorted(self.allowed_tools),
                "protected": list(self.protected),
                "home": self.home,
                "read_roots": list(self.read_roots),
                "bash": self.bash,
                "git_guard": self.git_guard,
                "timeout_s": self.timeout_s,
                "hook_python": self.hook_python,
            },
            indent=2,
        )

    @classmethod
    def from_json(cls, text: str) -> GuardConfig:
        try:
            raw = json.loads(text)
            return cls(
                allowed_tools=frozenset(raw["allowed_tools"]),
                protected=tuple(raw["protected"]),
                home=str(raw["home"]),
                read_roots=tuple(raw["read_roots"]),
                bash=str(raw["bash"]),
                git_guard=str(raw["git_guard"]),
                timeout_s=float(raw["timeout_s"]),
                hook_python=str(raw["hook_python"]),
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"the guard config is not valid: {exc!r}") from exc


@dataclass(frozen=True)
class Decision:
    """``allow`` or ``deny`` for one tool call."""

    allow: bool
    reason: str = ""

    def to_json(self) -> str:
        if self.allow:
            return json.dumps({"decision": "allow"})
        return json.dumps({"decision": "deny", "reason": self.reason})


def _strings(value: Any) -> list[str]:
    """Every string in ``value``, however deeply it is nested."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return []


def _path_args(args: dict[str, Any]) -> list[str]:
    """The values of the arguments whose name says they hold a path."""
    found: list[str] = []
    for key, value in args.items():
        if PATH_KEY.search(key):
            found.extend(_strings(value))
    return found


def _with_home(text: str, home: str) -> str:
    """``text`` with ``~``, ``$HOME`` and ``${HOME}`` replaced by ``home``."""
    if not home:
        return text
    text = text.replace("${HOME}", home).replace("$HOME", home)
    return re.sub(r"(?:(?<=^)|(?<=[\s=:;|&(<>]))~(?=/|\s|$)", home, text)


def _absolute(text: str, cwd: str, home: str) -> str:
    """``text`` as a normalized absolute path: ``~`` and ``$HOME`` expanded, a relative
    path taken from ``cwd``, ``..`` and symlinks resolved."""
    path = _with_home(text.strip(), home)
    if not os.path.isabs(path):
        path = os.path.join(cwd or "/", path)
    return os.path.realpath(os.path.normpath(path))


def _under(path: str, roots: Sequence[str]) -> bool:
    for root in roots:
        base = os.path.realpath(os.path.normpath(root))
        if path == base or path.startswith(base.rstrip("/") + "/"):
            return True
    return False


def _flat(command: str, home: str) -> str:
    """A command line with what hides a name taken out: ``$HOME`` and ``~`` replaced,
    and quotes, backslashes and backticks removed (``.ag"ents"`` is ``.agents``)."""
    text = _with_home(command.replace("\\\n", ""), home)
    return re.sub(r"[\\'\"`]", "", text)


def _expansions(token: str, cwd: str) -> list[str]:
    """What a word in a command line may name: itself, and, when it holds glob
    characters, the paths it matches from ``cwd``."""
    if not GLOB_CHARS.search(token):
        return [token]
    pattern = token if os.path.isabs(token) else os.path.join(cwd or "/", token)
    matches = []
    try:
        for match in glob.iglob(pattern):
            matches.append(match)
            if len(matches) >= GLOB_LIMIT:
                break
    except OSError:
        return [token]
    return matches or [token]


def names_protected(command: str, cwd: str, config: GuardConfig) -> bool:
    """Whether a shell command line names a protected path or a self-protection marker.

    Defence in depth: the line is read through ``~``, ``$HOME``, quote-splitting, ``..``
    from the working directory and globs. What a script it runs will do is not known.
    """
    flat = _flat(command, config.home)
    if any(marker in flat for marker in SELF_PROTECTION_MARKERS):
        return True
    roots = [r for r in config.protected if r]
    for root in roots:
        if root in flat or os.path.realpath(root) in flat:
            return True
    for token in re.split(r"[\s;|&()<>=:,]+", flat):
        if "/" not in token and not GLOB_CHARS.search(token):
            continue
        for candidate in _expansions(token, cwd):
            if _under(_absolute(candidate, cwd, config.home), roots):
                return True
    return False


def _ask_git_guard(command: str, config: GuardConfig, run: Runner) -> Decision:
    """The operator's ``git-guard.sh --headless`` on ``command``, as an allow or a deny."""
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    env = dict(os.environ)
    env["GIT_GUARD_TIMEOUT_S"] = GIT_GUARD_OWN_LIMIT_S
    # The script's own python is the one this hook runs under: the interpreter the
    # operator named, which the worker cannot write, not whatever ``python3`` the
    # script's search path finds.
    env["GIT_GUARD_PYTHON"] = config.hook_python or sys.executable
    try:
        done = run(
            [config.bash, config.git_guard, "--headless"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=config.timeout_s,
            check=False,
            env=env,
            # Not the worker's working directory: a module or a git config in it must
            # not be found by what the script starts.
            cwd="/",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Decision(False, f"the git guard could not run ({type(exc).__name__})")
    if done.returncode != 0:
        return Decision(False, f"the git guard exited with status {done.returncode}")
    lines = done.stdout.strip().splitlines()
    if len(lines) != 1:
        return Decision(False, "the git guard's answer could not be read")
    try:
        verdict = json.loads(lines[0])
        decision = verdict["verdict"]
        reason = str(verdict.get("reason", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return Decision(False, "the git guard's answer could not be read")
    if decision == "allow":
        return Decision(True)
    if decision == "deny":
        return Decision(False, reason or "the git guard refused this command")
    return Decision(False, "the git guard's answer could not be read")


def decide(payload: Any, config: GuardConfig, *, run: Runner = subprocess.run) -> Decision:
    """The decision for one ``PreToolUse`` payload.

    ``run`` is :func:`subprocess.run`, replaceable for tests. Anything this does not
    understand is a deny.
    """
    if not isinstance(payload, dict):
        return Decision(False, "the hook payload is not an object")
    call = payload.get("toolCall")
    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
        return Decision(False, "the hook payload names no tool")
    name: str = call["name"]
    raw_args = call.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    raw_cwd = payload.get("cwd")
    cwd: str = raw_cwd if isinstance(raw_cwd, str) else ""

    if name not in config.allowed_tools:
        return Decision(False, f"the tool {name!r} is not allowed for this worker")

    protected = [r for r in config.protected if r]
    if name in WRITE_TOOLS:
        for text in _path_args(args):
            path = _absolute(text, cwd, config.home)
            if _under(path, protected):
                return Decision(False, f"{name} may not write {path}: it holds the worker's guard")
            if (
                os.path.basename(path) == "hooks.json"
                and os.path.basename(os.path.dirname(path)) == ".agents"
            ):
                return Decision(False, f"{name} may not write {path}: a hooks file")

    if name in READ_TOOLS:
        schema = READ_TOOL_SCHEMA[name]
        unknown = sorted(set(args) - set(schema))
        if unknown:
            return Decision(
                False,
                f"{name} was called with argument(s) {', '.join(map(repr, unknown))} that the "
                "guard does not know, so it cannot tell what they read",
            )
        workspace = payload.get("workspacePaths")
        roots = [w for w in workspace if isinstance(w, str)] if isinstance(workspace, list) else []
        roots += [cwd, *config.read_roots] if cwd else list(config.read_roots)
        for arg, kind in schema.items():
            if kind != "path" or arg not in args:
                continue
            value = args[arg]
            if not isinstance(value, str):
                return Decision(False, f"{name}: {arg} is not text, so it cannot be judged")
            path = _absolute(value, cwd, config.home)
            if not _under(path, roots):
                return Decision(
                    False,
                    f"{name} may not read {path}: it is outside the workspace and the read roots",
                )

    if name == SHELL_TOOL:
        command = args.get("CommandLine")
        if not isinstance(command, str):
            return Decision(False, "the shell command is not text")
        where = args.get("Cwd")
        if isinstance(where, str) and where:
            path = _absolute(where, cwd, config.home)
            if _under(path, protected):
                return Decision(False, f"a shell command may not run in {path}")
            cwd = path
        if names_protected(command, cwd, config):
            return Decision(
                False, "a shell command may not name the worker's guard or agy's config"
            )
        return _ask_git_guard(command, config, run)

    return Decision(True)


def _on_alarm(_signum: int, _frame: object) -> None:
    raise OutOfTime


def main(argv: Sequence[str], stdin_text: str, *, run: Runner = subprocess.run) -> str:
    """The hook entry point: ``argv[0]`` is the config path; returns the line to print.

    The whole run is held to :data:`HOOK_BUDGET_S` by an interval timer, so a command
    whose glob expansion or whose operator guard is slow is denied here, in time, instead
    of being let through by ``agy``'s own timeout.
    """
    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, HOOK_BUDGET_S)
    try:
        with open(argv[0], encoding="utf-8") as handle:
            config = GuardConfig.from_json(handle.read())
        if not config.git_guard:
            beside = os.path.join(os.path.dirname(os.path.abspath(argv[0])), "git-guard.sh")
            config = dataclasses.replace(config, git_guard=beside)
        return decide(json.loads(stdin_text), config, run=run).to_json()
    except OutOfTime:
        return Decision(
            False, f"the agy guard could not judge this tool call within {HOOK_BUDGET_S:g} s"
        ).to_json()
    except Exception:  # fail closed: every error is a deny
        return DENY_ON_ERROR
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def content_hash(path: str) -> str:
    """The SHA-256 of a file's content, or ``""`` when it cannot be read."""
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return ""


_SELF_TEST_CACHE: dict[str, str | None] = {}


def _shell_payload(command: str) -> dict[str, Any]:
    return {"toolCall": {"id": "self-test", "name": SHELL_TOOL, "args": {"CommandLine": command}}}


def self_test(
    git_guard: str, *, bash: str = "/bin/bash", run: Runner = subprocess.run
) -> str | None:
    """Why the operator's guard does not work as the adapter needs, or ``None``.

    One benign command must be allowed and one forbidden command denied, so a guard
    that is broken in either direction fails: one that denies everything would stop
    every worker, and one that allows everything would gate nothing. The answer is kept
    per content hash of the script, so it is checked again when the script changes and
    not for every dispatch.
    """
    digest = content_hash(git_guard)
    if not digest:
        return f"the git guard {git_guard} cannot be read"
    if digest in _SELF_TEST_CACHE:
        return _SELF_TEST_CACHE[digest]
    config = GuardConfig(
        allowed_tools=frozenset({SHELL_TOOL}), protected=(), bash=bash, git_guard=git_guard
    )
    benign = decide(_shell_payload("git status"), config, run=run)
    forbidden = decide(_shell_payload("git push --force origin main"), config, run=run)
    problem: str | None = None
    if not benign.allow:
        problem = f"the git guard denied a harmless command (git status): {benign.reason}"
    elif forbidden.allow:
        problem = "the git guard allowed a forbidden command (a force-push)"
    _SELF_TEST_CACHE[digest] = problem
    return problem


if __name__ == "__main__":  # pragma: no cover - exercised through the hook command in test_agy_root
    print(main(sys.argv[1:], sys.stdin.read()))
