"""The ``PreToolUse`` hook that holds an ``agy`` worker to the operator's git rules (ADR-0045).

``agy`` runs this for every tool call of a worker, from a ``hooks.json`` in a
per-account root the runner builds and passes with ``--add-dir``
(:mod:`claude_task_runner.backends.agy.root`). It reads the hook payload on stdin
and prints one decision, ``{"decision": "allow"}`` or ``{"decision": "deny",
"reason": ...}``; ``agy`` blocks the call on a deny.

The guard is an adapter and holds no git rules. For a shell command it hands the
operator's ``git-guard.sh`` (claude-setup's ``bin/git-guard.sh``) the payload that
script already reads, ``{"tool_name": "Bash", "tool_input": {"command": ...}}``,
and turns its answer into ``agy``'s: ``deny`` and ``ask`` are a deny (a headless
worker has nobody to ask), no output is an allow. The rules stay in one place.

Three properties make it a gate and not a suggestion:

* **It denies by default.** Only the tools named in the config are allowed, so a
  tool ``agy`` adds later (a browser, an MCP call, a subagent, a scheduler) is
  refused until the operator adds it.
* **It fails closed.** ``agy`` runs a hook that cannot start, times out or prints
  invalid JSON as if it said nothing, which lets the call through. This module
  prints a deny on any error of its own, and the hook command the root writes
  prints one when this module cannot run at all.
* **It protects itself.** A write to the hook root or to ``agy``'s own
  configuration, and a shell command that names either, is denied.

It prints ``allow`` explicitly for what it passes: ``agy`` reads ``{}`` as a deny,
and an ``allow`` does not widen the worker's ``permissions.allow`` rules (both
verified against ``agy`` 1.5.29).
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_task_runner.config.paths import TaskPathError, expand_task_path

GIT_GUARD_TIMEOUT_S = 10.0
"""How long the operator's guard may take. ``agy`` ends a hook at 30 s and then
lets the call through, so this stays well under it."""

WRITE_TOOLS = frozenset(
    {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "sed_file"}
)
"""Tools that change a file: a path they name must not be a protected one."""

SHELL_TOOL = "run_command"
"""The tool whose command line the operator's guard judges."""

SELF_PROTECTION_MARKERS = ("hooks.json", ".gemini/config")
"""A shell command naming one of these is refused: they are where ``agy`` keeps
the hooks it runs, and an edit of either would end the gate."""


@dataclass(frozen=True)
class GuardConfig:
    """What the guard needs, written beside the hooks by :mod:`...agy.root`."""

    git_guard: str
    """The operator's ``git-guard.sh``."""
    allowed_tools: frozenset[str]
    protected: tuple[str, ...]
    """Absolute paths no tool may write and no command may name."""
    timeout_s: float = GIT_GUARD_TIMEOUT_S

    def to_json(self) -> str:
        return json.dumps(
            {
                "git_guard": self.git_guard,
                "allowed_tools": sorted(self.allowed_tools),
                "protected": list(self.protected),
                "timeout_s": self.timeout_s,
            },
            indent=2,
        )

    @classmethod
    def from_json(cls, text: str) -> GuardConfig:
        try:
            raw = json.loads(text)
            return cls(
                git_guard=str(raw["git_guard"]),
                allowed_tools=frozenset(raw["allowed_tools"]),
                protected=tuple(raw["protected"]),
                timeout_s=float(raw["timeout_s"]),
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


DENY_ON_ERROR = json.dumps(
    {"decision": "deny", "reason": "the agy guard could not judge this tool call"}
)
"""What the hook command prints when this module cannot run (see ``root.py``)."""

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _string_values(value: Any) -> list[str]:
    """Every string in ``value``, however deeply it is nested."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _string_values(v)]
    if isinstance(value, list | tuple):
        return [s for v in value for s in _string_values(v)]
    return []


def _resolved(text: str) -> Path | None:
    """``text`` as an absolute resolved path, or ``None`` when it is not one."""
    candidate = text.strip()
    try:
        if candidate.startswith("~"):
            return Path(expand_task_path(candidate, "path")).resolve()
    except TaskPathError:
        return None
    if candidate.startswith("/"):
        try:
            return Path(candidate).resolve()
        except (OSError, RuntimeError):
            return None
    return None


def _inside(path: Path, protected: Sequence[str]) -> bool:
    for root in protected:
        base = Path(root).resolve()
        if path == base or base in path.parents:
            return True
    return False


def _names_protected(command: str, protected: Sequence[str]) -> bool:
    """Whether a shell command line names a protected path or a self-protection marker."""
    if any(marker in command for marker in SELF_PROTECTION_MARKERS):
        return True
    for root in protected:
        if root in command or str(Path(root).resolve()) in command:
            return True
    # ``~/.gemini`` spelled with a tilde, which the expanded roots above miss.
    return any(Path(root).name == ".gemini" and "~/.gemini" in command for root in protected)


def _ask_git_guard(command: str, config: GuardConfig, run: Runner) -> Decision:
    """The operator's ``git-guard.sh`` on ``command``, as an allow or a deny."""
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    try:
        done = run(
            ["bash", config.git_guard],
            input=payload,
            capture_output=True,
            text=True,
            timeout=config.timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Decision(False, f"the git guard could not run ({type(exc).__name__})")
    if done.returncode != 0:
        return Decision(False, f"the git guard exited with status {done.returncode}")
    out = done.stdout.strip()
    if not out:
        return Decision(True)
    try:
        verdict = json.loads(out)["hookSpecificOutput"]
        decision = verdict["permissionDecision"]
        reason = str(verdict.get("permissionDecisionReason", ""))
    except (ValueError, KeyError, TypeError):
        return Decision(False, "the git guard's answer could not be read")
    if decision == "allow":
        return Decision(True)
    return Decision(False, reason or f"the git guard said {decision}")


def decide(payload: Any, config: GuardConfig, *, run: Runner = subprocess.run) -> Decision:
    """The decision for one ``PreToolUse`` payload.

    ``run`` is :func:`subprocess.run`, replaceable for tests. Anything this does
    not understand is a deny.
    """
    if not isinstance(payload, dict):
        return Decision(False, "the hook payload is not an object")
    call = payload.get("toolCall")
    if not isinstance(call, dict) or not isinstance(call.get("name"), str):
        return Decision(False, "the hook payload names no tool")
    name: str = call["name"]
    raw_args = call.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

    if name not in config.allowed_tools:
        return Decision(False, f"the tool {name!r} is not allowed for this worker")

    if name in WRITE_TOOLS:
        for text in _string_values(args):
            path = _resolved(text)
            if path is not None and _inside(path, config.protected):
                return Decision(False, f"{name} may not write {path}: it holds the worker's guard")

    if name == SHELL_TOOL:
        command = args.get("CommandLine")
        if not isinstance(command, str):
            return Decision(False, "the shell command is not text")
        if _names_protected(command, config.protected):
            return Decision(
                False, "a shell command may not name the worker's guard or agy's config"
            )
        return _ask_git_guard(command, config, run)

    return Decision(True)


def main(argv: Sequence[str], stdin_text: str) -> str:
    """The hook entry point: ``argv[0]`` is the config path; returns the line to print."""
    try:
        config = GuardConfig.from_json(Path(argv[0]).read_text(encoding="utf-8"))
        return decide(json.loads(stdin_text), config).to_json()
    except Exception:  # fail closed: every error is a deny
        return DENY_ON_ERROR


_SELF_TEST_CACHE: dict[tuple[str, int, int], str | None] = {}


def _shell_payload(command: str) -> dict[str, Any]:
    return {"toolCall": {"id": "self-test", "name": SHELL_TOOL, "args": {"CommandLine": command}}}


def self_test(git_guard: str, *, run: Runner = subprocess.run) -> str | None:
    """Why the operator's guard does not work as the adapter needs, or ``None``.

    One benign command must be allowed and one forbidden command denied, so a
    guard that is broken in either direction fails: one that denies everything
    would stop every worker, and one that allows everything would gate nothing.
    The answer is kept per (path, mtime, size) of the script, so it is checked
    again when the script changes and not for every dispatch.
    """
    try:
        info = Path(git_guard).stat()
    except OSError as exc:
        return f"the git guard {git_guard} cannot be read: {exc.strerror or exc}"
    key = (git_guard, info.st_mtime_ns, info.st_size)
    if key in _SELF_TEST_CACHE:
        return _SELF_TEST_CACHE[key]
    config = GuardConfig(git_guard=git_guard, allowed_tools=frozenset({SHELL_TOOL}), protected=())
    benign = decide(_shell_payload("git status"), config, run=run)
    forbidden = decide(_shell_payload("git push --force origin main"), config, run=run)
    problem: str | None = None
    if not benign.allow:
        problem = f"the git guard denied a harmless command (git status): {benign.reason}"
    elif forbidden.allow:
        problem = "the git guard allowed a forbidden command (a force-push)"
    _SELF_TEST_CACHE[key] = problem
    return problem


if __name__ == "__main__":  # pragma: no cover - exercised through the hook command in test_agy_root
    print(main(sys.argv[1:], sys.stdin.read()))
