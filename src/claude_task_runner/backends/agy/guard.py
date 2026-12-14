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

This hook refuses writes to the *listed protected paths only*. It does not confine a worker's
writes to its task root: a command may write anywhere else the worker's user can, and what is
not named in the text (a script that opens a path, a variable it cannot evaluate) is not
caught. The separate Unix user is the barrier; what is written here is the part of the defence
that stops a model from the forbidden git commands and the plain ways of writing its own guard.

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
import fnmatch
import glob
import hashlib
import itertools
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import time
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

PATH_KEY = re.compile(r"path|file|dir|cwd|folder|root", re.IGNORECASE)
"""Argument names that hold a path (``Path``, ``TargetFile``, ``SearchDirectory``, ``Cwd``)."""

TEXT_KEY = re.compile(
    r"(content|contents|text|replacement|instruction|description|diff|patch)$", re.I
)
"""Argument names that end in what they hold being text, not a place: ``TargetContent`` (the
text a replacement looks for), ``FileContent``. A name that merely contains one
(``ContentPath``) still holds a path."""

LINKING = re.compile(r"(?:^|/)(?:ln|cp|link|install)$")
"""A command that can make a link a later word of the line writes through."""

WRITE_VALUE_ARGS = frozenset(
    {
        "Overwrite",
        "EmptyFile",
        "StartLine",
        "EndLine",
        "AllowMultiple",
        "Description",
        "Instruction",
        "Complexity",
        "ReplacementChunks",
        "CodeMarkdownLanguage",
        "IsArtifact",
        "ArtifactMetadata",
    }
)
"""Arguments of a write tool that hold a value, not a place, besides those whose name says a path
or ends as a text (:data:`PATH_KEY`, :data:`TEXT_KEY`). **An argument that is none of these is a
deny**, as for the read tools: the guard cannot tell what a name it does not know writes, and a
name it knows wrong costs a refused call."""

READERS = frozenset(
    {
        "cat", "less", "more", "head", "tail", "grep", "egrep", "fgrep", "rg", "ls", "stat",
        "readlink", "realpath", "file", "wc", "diff", "cmp", "md5sum", "sha1sum", "sha224sum",
        "sha256sum", "sha384sum", "sha512sum", "du", "df", "which", "type", "echo",
        "printf", "test", "[", "[[",
    }
)  # fmt: skip
"""Commands that only read their operands: an operand with an expansion the guard cannot evaluate
is not a place written. ``find`` is one without an action that writes (:data:`FIND_ACTIONS`), and
``git`` with a reading subcommand (:data:`GIT_READS`). **Every operand of any other command is
taken to be written** (:func:`_written`), so a writer nobody listed (``curl -o``, ``git clone``,
``sed -i``, ``zip``) is judged like ``tee``."""

SYNTAX = frozenset(
    {
        "for", "select", "case", "esac", "in", "fi", "done", "function", "true", "false", ":",
        "cd", "pushd", "popd", "export", "readonly", "unset", "local", "declare", "typeset",
        "read", "set", "shift", "return", "exit", "break", "continue", "wait", "alias",
        "unalias", "let",
    }
)  # fmt: skip
"""Shell keywords and builtins whose operands are names, words or directories, not files
written (a ``cd`` target is followed by the directory tracker instead)."""

STARTERS = frozenset({"then", "do", "else", "elif", "if", "while", "until", "!", "{"})
"""Words that stand before the command they introduce."""

WRAPPERS = frozenset(
    {
        "env", "sudo", "doas", "time", "nice", "nohup", "exec", "setsid", "stdbuf", "timeout",
        "ionice", "xargs", "command", "builtin", "chrt", "flock", "unbuffer",
    }
)  # fmt: skip
"""Commands that run another: the program is the first word after them that is not an option, an
option's value, or one of the positional arguments the wrapper takes (``flock``'s lock file,
``timeout``'s duration). ``command -v`` and ``command -V`` therefore name no program that runs."""

WRAPPER_VALUE_OPTIONS = {
    "sudo": frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U", "-D", "-R"}),
    "doas": frozenset({"-u"}),
    "env": frozenset({"-C", "-u", "-S"}),
    "nice": frozenset({"-n"}),
    "ionice": frozenset({"-c", "-n", "-p", "-t"}),
    "timeout": frozenset({"-s", "-k"}),
    "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a"}),
    "flock": frozenset({"-w", "-E"}),
    "exec": frozenset({"-a"}),
}
"""The options of each wrapper that take the next word as their value, so that the value is not
taken for the program (``sudo -u bob cat``)."""

WRAPPER_POSITIONALS = {"flock": 1, "chrt": 1, "timeout": 1}
"""How many positional arguments a wrapper takes before the command it runs."""

WRITING_OPTIONS = {
    "less": frozenset({"-o", "-O", "--log-file", "--LOG-FILE"}),
    "rsync": frozenset(
        {
            "--log-file", "--write-batch", "--only-write-batch", "--backup-dir", "--partial-dir",
            "--temp-dir",
        }
    ),
}  # fmt: skip
"""Options of a command that otherwise only reads (``less``) or whose last operand is the only
one written (``rsync``) that take a path they write to; the value counts as written."""

CONFIGURED_TEXT = re.compile(
    r"(?:GIT_PAGER|PAGER|GIT_EDITOR|EDITOR|VISUAL|GIT_EXTERNAL_DIFF|GIT_SSH_COMMAND|GIT_ASKPASS"
    r"|SSH_ASKPASS)\+?="
)
"""An assignment on the line of a variable that names a program ``git`` runs; with one, a
``git`` that would only read runs configured text, and is not taken for a reader."""

SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "csh", "tcsh"})
"""Commands that read a script from their standard input: a quoted heredoc fed to one is a
script, judged line by line (``busybox sh`` too), where one fed to ``cat`` is data."""

MAX_SUBSTITUTION_DEPTH = 4
"""How deep ``$(...)``, backticks and ``<(...)`` nest before a line is refused at once."""

GIT_READS = frozenset(
    {
        "status", "log", "diff", "show", "rev-parse", "ls-files", "grep", "blame", "rev-list",
        "describe", "shortlog", "ls-tree", "cat-file",
    }
)  # fmt: skip
"""``git`` subcommands that only read (``branch``, ``tag`` and ``remote`` do when they have no
operand, or only ``-v``)."""

FIND_ACTIONS = re.compile(r"-(?:exec|execdir|ok|okdir|delete|fprint\w*|fls)\Z")
"""``find`` primaries that write or run something."""

MAX_DIRECTORY_CHANGES = 64
"""Most ``cd`` / ``pushd`` / ``popd`` / ``-C`` of one command line the guard follows; a line with
more is refused at once, since each adds a directory every word is judged from."""

DIRECTORY_CHANGES = frozenset({"cd", "pushd", "-C", "--chdir", "--directory"})
"""Words after which the next one is a directory the rest of the line works from. The ones that
are options (``env -C``, ``make -C``, ``git -C``, ``tar -C``) are read as a ``cd``."""

GENERIC_NAMES = frozenset(
    {
        "state", "data", "build", "tmp", "temp", "run", "lib", "var", "cache", "work",
        "workspace", "src", "out", "output", "log", "logs", "bin", "etc", "opt", "usr",
        "dist", "target", "test", "tests", "docs", "app",
    }
)  # fmt: skip
"""Directory names so ordinary that a relative path that merely starts with one (``state/x``,
``build/log``) is not taken for a path inside a protected directory of that name: for these the
last two components of the protected path have to match (:func:`_could_be_inside`)."""

BRACE_LIMIT = 512
"""Most words a brace expression in a command line is expanded to; a command that makes more is
denied, since the guard cannot say what it names."""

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


def _path_args(value: Any, holds_path: bool = False) -> list[str]:
    """The strings in the arguments whose name says they hold a path, at any depth.

    A name that matches :data:`PATH_KEY` and does not end like :data:`TEXT_KEY` holds a
    path, and so does everything under it; a list or an object of other names is searched.
    """
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            holds = holds_path or bool(PATH_KEY.search(name) and not TEXT_KEY.search(name))
            found.extend(_path_args(item, holds))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_path_args(item, holds_path))
    elif isinstance(value, str) and holds_path:
        found.append(value)
    return found


_TILDE = re.compile(r"(?:^|(?<=[\s=:;|&(<>{,]))~([A-Za-z0-9_.+-]*)(?=/|[\s,}:;|&)<>]|$)")
"""A tilde-prefix as bash reads one: at the start of a word, after ``=`` or ``:``, or after
a ``{`` or ``,`` of a brace expression; ``~``, ``~user``, ``~+`` or ``~-``."""


def _with_home(text: str, home: str, cwd: str = "") -> str:
    """``text`` with ``$HOME``, ``${HOME}`` and the tilde-prefixes replaced.

    ``~`` is ``home``, ``~user`` that user's home (left as it is when there is no such
    user, as in bash), and ``~+`` and ``~-`` the working directory: the directory before a
    ``cd`` is not known, and the working directory is where a command starts.
    """
    if not home:
        return text
    text = text.replace("${HOME}", home).replace("$HOME", home)

    def expand(match: re.Match[str]) -> str:
        name = match.group(1)
        if not name:
            return home
        if name in ("+", "-"):
            return cwd or match.group(0)
        try:
            return pwd.getpwnam(name).pw_dir
        except KeyError:
            return match.group(0)

    return _TILDE.sub(expand, text)


def _absolute(text: str, cwd: str, home: str) -> str:
    """``text`` as a normalized absolute path: ``~`` and ``$HOME`` expanded, a relative
    path taken from ``cwd``, ``..`` and symlinks resolved."""
    path = _with_home(text.strip(), home, cwd)
    if not os.path.isabs(path):
        path = os.path.join(cwd or "/", path)
    return os.path.realpath(os.path.normpath(path))


def _lexical(text: str, cwd: str, home: str) -> str:
    """``text`` as an absolute path with ``~``/``$HOME`` expanded and ``..`` folded, but with no
    symlink followed: the name the tool was given, which :func:`_absolute` replaces by the name
    of what it resolves to."""
    path = _with_home(text.strip(), home, cwd)
    if not os.path.isabs(path):
        path = os.path.join(cwd or "/", path)
    return os.path.normpath(path)


def _through_a_linked_agents(lexical: str) -> bool:
    """Whether a directory called ``.agents`` on the way to ``lexical`` is a symlink: a write
    through it lands in the directory it points at, where no name says ``.agents``."""
    parts = lexical.split(os.sep)
    for index, part in enumerate(parts[:-1]):
        if part == ".agents" and os.path.islink(os.sep.join(parts[: index + 1])):
            return True
    return False


def _real(roots: Sequence[str]) -> list[str]:
    return [os.path.realpath(os.path.normpath(root)) for root in roots]


def _under_real(path: str, real_roots: Sequence[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in real_roots)


def _under(path: str, roots: Sequence[str]) -> bool:
    return _under_real(path, _real(roots))


@dataclasses.dataclass
class _Word:
    """One word of a shell command line, as far as the guard reads one."""

    literal: str
    """Its characters, quotes removed, with each expansion the guard cannot evaluate standing as
    :data:`_UNKNOWN` (what is inside a ``$(...)`` is not read)."""
    unknown: bool
    """It holds an expansion the guard cannot evaluate: ``$(...)``, backticks, or a ``$name`` or
    ``${name}`` other than ``$HOME`` and ``$PWD``."""
    first_unknown: str
    """The text of the first such expansion, as written (``$(echo /home/a)``); empty when none."""
    redirect: bool
    """It is the target of a ``>`` redirection."""
    segment: int
    """The simple command it belongs to: the words between two ``;``, ``|``, ``&`` or newlines."""
    follows_directory_change: bool
    """It is the word after one of :data:`DIRECTORY_CHANGES` (past options such as ``cd -P``): it
    names the directory the rest of the line works from."""
    after_cd: bool
    """It is that word after ``cd`` or ``pushd`` (not an option such as ``-C``), whose relative
    target bash looks for through ``CDPATH``."""


_UNKNOWN = "\x00"
_SEPARATORS = ";|&\n"
_REDIRECTS_AND_GROUPS = "<>()"
_KNOWN_NAMES = frozenset({"HOME", "PWD"})
_SPECIAL_PARAMETERS = "@*#?!$-0123456789"
_NAME = re.compile(r"[A-Za-z_]\w*")


class _Lexer:
    """Cuts a command line into words with the little of shell syntax the guard needs: quotes,
    escapes, ``#`` comments, ``$(...)``, backticks, ``$name`` / ``${name}``, separators and ``>``.
    It does not run or parse anything else, and reads what is inside ``$(...)`` as one unknown."""

    def __init__(self, command: str) -> None:
        self._text = command
        self._words: list[_Word] = []
        self._literal: list[str] = []
        self._unknown = False
        self._first_unknown = ""
        self._open = False
        self._redirect_next = False
        self._redirect_this = False
        self._segment = 0
        self._directory_pending = False
        self._directory_command = ""

    def _unknown_expansion(self, start: int, end: int) -> int:
        self._unknown = True
        self._first_unknown = self._first_unknown or self._text[start:end]
        self._literal.append(_UNKNOWN)
        return end

    def _expansion(self, start: int) -> int:
        """Read the expansion at ``start`` (a ``$`` or a backtick); the index after it."""
        text, n = self._text, len(self._text)
        self._open = True
        if text[start] == "`":
            end = start + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            return self._unknown_expansion(start, min(end + 1, n))
        after = text[start + 1 : start + 2]
        if after == "(":
            depth, end = 0, start + 1
            while end < n:
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                end += 1
                if depth == 0:
                    break
            return self._unknown_expansion(start, end)
        if after == "{":
            close = text.find("}", start)
            close = n - 1 if close < 0 else close
            if text[start + 2 : close] in _KNOWN_NAMES:
                return close + 1
            return self._unknown_expansion(start, close + 1)
        match = _NAME.match(text, start + 1)
        if match:
            if match.group(0) in _KNOWN_NAMES:
                return match.end()
            return self._unknown_expansion(start, match.end())
        if after and after in _SPECIAL_PARAMETERS:
            return self._unknown_expansion(start, start + 2)
        self._literal.append("$")
        return start + 1

    def _end_word(self) -> None:
        if not self._open:
            return
        literal = "".join(self._literal)
        names_the_directory = self._directory_pending and not literal.startswith("-")
        self._words.append(
            _Word(
                literal,
                self._unknown,
                self._first_unknown,
                self._redirect_this,
                self._segment,
                names_the_directory,
                names_the_directory and self._directory_command in ("cd", "pushd"),
            )
        )
        # The word after cd, pushd, -C, --chdir or --directory (past options such as ``cd -P``).
        if literal in DIRECTORY_CHANGES:
            self._directory_command = os.path.basename(literal)
        self._directory_pending = (
            self._directory_pending and not names_the_directory
        ) or literal in DIRECTORY_CHANGES
        self._literal, self._unknown, self._first_unknown = [], False, ""
        self._open, self._redirect_this = False, False

    def words(self) -> list[_Word]:
        text, n, i, quote = self._text, len(self._text), 0, ""
        while i < n:
            char = text[i]
            if quote == "'":
                if char == "'":
                    quote = ""
                else:
                    self._literal.append(char)
                i += 1
            elif char == "\\" and i + 1 < n:
                self._literal.append(text[i + 1])
                self._open = True
                i += 2
            elif char in "$`":
                i = self._expansion(i)
            elif quote:
                if char == quote:
                    quote = ""
                else:
                    self._literal.append(char)
                i += 1
            elif char == "#" and not self._open:
                end = text.find("\n", i)  # a comment: nothing in it is run
                i = n if end < 0 else end
            elif char in "'\"":
                quote, self._open = char, True
                i += 1
            elif char.isspace() or char in _SEPARATORS or char in _REDIRECTS_AND_GROUPS:
                self._end_word()
                if char in _SEPARATORS:
                    self._segment += 1
                    self._directory_pending = False
                if char == ">":
                    self._redirect_next = True
                i += 1
            else:
                self._literal.append(char)
                self._open = True
                i += 1
            if self._open and self._redirect_next and not self._redirect_this:
                self._redirect_this, self._redirect_next = True, False
        self._end_word()
        return self._words


_ASSIGNMENT = re.compile(r"(?:(?:export|declare|local|readonly|typeset)[ \t]+(?:-\w+[ \t]+)*)?")
_UNEVALUATED = re.compile(r"`|\$\(|\$\{(?!HOME\}|PWD\})|\$(?!HOME\b|PWD\b)[A-Za-z_@*#?!$0-9-]")
_VARIABLE = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)")
_NAMEREF = re.compile(
    r"\b(?:declare|local|typeset)\b(?:[ \t]+-\w+)*[ \t]+-\w*n\w*(?:[ \t]+-\w+)*"
    r"[ \t]+([A-Za-z_]\w*)(?:=([A-Za-z_]\w*))?"
)
_HOME_TOUCHED = re.compile(r"(?<![\w$])(?<!\$\{)HOME(?!\w)(?!=)")
_REASSIGNED_HOME = "$REASSIGNED_HOME"
"""What ``~`` and ``$HOME`` become after ``HOME`` is assigned something the guard cannot
evaluate: a name that stands for the home (:class:`_Standing`)."""
_WORD_END = " \t\n;&|()"


class _Assignments:
    """Reads the simple assignments a command line makes (``d=.gemini; ... ~/$d/s``) and writes
    the line back with each later ``$d`` / ``${d}`` replaced by its value, so that what the guard
    judges is what the shell expands. A name assigned more than once, or to something the guard
    cannot evaluate (``d=$(pwd)``), is left as it is."""

    def __init__(self, command: str, follow_home: bool = False) -> None:
        self._text = command
        self._values: dict[str, str | None] = {}
        # ``declare -n r=d``: ``$r`` is whatever ``d`` is when it is read, so neither is evaluated.
        self._namerefs = {
            name for match in _NAMEREF.finditer(command) for name in match.groups() if name
        }
        self._follow_home = follow_home
        self._home_assigned = False
        self._home_value: str | None = None
        # Any other bare mention of HOME (``HOME+=x``, ``read HOME``, ``unset HOME``, ``export
        # HOME``) may change it: from there on it is not evaluable.
        self._home_marks = [m.start() for m in _HOME_TOUCHED.finditer(command)]

    def _lookup(self, name: str) -> str | None:
        """What ``$name`` is replaced by, or ``None`` to leave it. ``HOME`` is left (the
        configured home) unless the line is read as one that has changed it."""
        if name == "HOME":
            if not (self._follow_home and self._home_assigned):
                return None
            return self._home_value if self._home_value is not None else _REASSIGNED_HOME
        return self._values.get(name)

    def _substituted(self, text: str) -> str:
        def value(match: re.Match[str]) -> str:
            known = self._lookup(match.group(1) or match.group(2))
            return match.group(0) if known is None else known

        return _VARIABLE.sub(value, text)

    def _value_end(self, start: int) -> int:
        """Where the value that starts at ``start`` ends: at a blank or a separator outside quotes
        and outside a ``$(...)``."""
        text, n, i, quote, depth = self._text, len(self._text), start, "", 0
        while i < n:
            char = text[i]
            if char == "\\" and quote != "'":
                i += 2
                continue
            if quote:
                quote = "" if char == quote else quote
            elif char in "'\"":
                quote = char
            elif char == "$" and text[i + 1 : i + 2] == "(":
                depth += 1
                i += 1
            elif depth and char == ")":
                depth -= 1
            elif not depth and char in _WORD_END:
                break
            i += 1
        return min(i, n)

    def _bare_uses(self, name: str) -> int:
        """How often ``name`` stands in the line other than as ``$name`` or ``${name}``: the
        assignment itself, and every other way of writing to it (``d+=x``, ``read d``,
        ``for d in``, ``printf -v d``, ``unset d``, ``declare d``, ``(( d=1 ))``), or merely
        naming it."""
        return len(re.findall(rf"(?<![\w$])(?<!\$\{{){re.escape(name)}(?!\w)", self._text))

    def _record(self, name: str, raw: str) -> str:
        """Note ``name = raw`` and return ``raw`` with the variables it uses replaced. A name is
        evaluated only if it is assigned by this one ``name=value`` and appears nowhere else in
        the line other than as ``$name``: anything else may change it, and is left unevaluated."""
        replaced = self._substituted(raw)
        plain = re.sub(r"[\\'\"]", "", replaced)
        evaluated = not (
            name in self._values
            or name in self._namerefs
            or self._bare_uses(name) != 1
            or _UNEVALUATED.search(plain)
        )
        if name == "HOME":
            # ``~`` and ``$HOME`` are the new value from here on, in the reading that follows it.
            self._home_assigned = True
            self._home_value = plain if evaluated else None
            self._values[name] = None
        else:
            self._values[name] = plain if evaluated else None
        return replaced

    @staticmethod
    def _bare_tilde(text: str, index: int, word_start: bool, quote: str) -> bool:
        """Whether the ``~`` at ``index`` is a whole tilde-prefix (``~`` alone, or before ``/``)
        at the start of a word, outside quotes: the one the shell reads from ``HOME``."""
        return word_start and not quote and text[index + 1 : index + 2] in ("", "/", *_WORD_END)

    def text(self) -> str:
        text, n = self._text, len(self._text)
        out: list[str] = []
        i, quote, word_start = 0, "", True
        while i < n:
            while self._home_marks and i >= self._home_marks[0]:
                self._home_marks.pop(0)
                self._home_assigned, self._home_value = True, None
            char = text[i]
            if quote == "'":
                quote = "" if char == "'" else quote
                out.append(char)
                i += 1
            elif char == "\\" and i + 1 < n:
                out.append(text[i : i + 2])
                i, word_start = i + 2, False
            elif char == "$":
                match = _VARIABLE.match(text, i)
                known = self._lookup(match.group(1) or match.group(2)) if match else None
                out.append(known if match and known is not None else char)
                i = match.end() if match and known is not None else i + 1
                word_start = False
            elif (
                char == "~"
                and self._follow_home
                and self._home_assigned
                and self._bare_tilde(text, i, word_start, quote)
            ):
                out.append(self._home_value if self._home_value is not None else _REASSIGNED_HOME)
                i, word_start = i + 1, False
            elif quote:
                quote = "" if char == quote else quote
                out.append(char)
                i += 1
            elif char == "#" and word_start:
                end = text.find("\n", i)
                end = n if end < 0 else end
                out.append(text[i:end])
                i = end
            elif char in "'\"":
                quote, word_start = char, False
                out.append(char)
                i += 1
            elif word_start and (head := _ASSIGNMENT.match(text, i)):
                named = _NAME.match(text, head.end())
                if named and text[named.end() : named.end() + 1] == "=":
                    end = self._value_end(named.end() + 1)
                    replaced = self._record(named.group(0), text[named.end() + 1 : end])
                    out.append(text[i : named.end() + 1] + replaced)
                    i, word_start = end, False
                else:
                    out.append(char)
                    i, word_start = i + 1, char in _WORD_END
            else:
                out.append(char)
                i, word_start = i + 1, char in _WORD_END
        return "".join(out)


def _evaluated(command: str) -> list[str]:
    """``command`` with the simple assignments it makes carried into the words that use them. A
    line that assigns ``HOME`` is read twice, since a ``~`` after it may be the configured home
    (a prefix assignment, ``HOME=/x cmd ~``, does not change its own command's ``~``) or the new
    value (``HOME=/x; cmd ~``): a word is refused if either reading refuses it."""
    plain = _Assignments(command).text()
    followed = _Assignments(command, follow_home=True).text()
    return [plain] if followed == plain else [plain, followed]


def _glob_matches_name(pattern: str, name: str, dotglob: bool) -> bool:
    """Whether the path component ``pattern`` can be ``name``: as the shell reads it, a wildcard
    does not match a leading dot (``shopt -s dotglob`` aside)."""
    if not dotglob and name.startswith(".") and not pattern.startswith("."):
        return False
    return fnmatch.fnmatchcase(name, pattern)


def _glob_names_protected(word: str, base: str, roots: Sequence[str], dotglob: bool) -> bool:
    """Whether ``word``, with its glob characters read as patterns component by component, can
    name a protected path or one beneath it, whether or not the path exists yet:
    ``touch ~/.gemin?/s`` creates a file under ``~/.gemini``."""
    if not GLOB_CHARS.search(word):
        return False
    path = os.path.normpath(word if os.path.isabs(word) else os.path.join(base, word))
    parts = [p for p in path.split("/") if p]
    for root in roots:
        names = [p for p in root.split("/") if p]
        if len(parts) >= len(names) and all(
            _glob_matches_name(pattern, name, dotglob)
            for pattern, name in zip(parts, names, strict=False)
        ):
            return True
    return False


def _stands_for_a_process_directory(name: str) -> bool:
    return any(fnmatch.fnmatchcase(target, name) for target in ("cwd", "root"))


def _names_a_proc_link(word: str) -> bool:
    """Whether ``word`` names ``/proc/<x>/cwd``, ``/proc/<x>/root`` or the ``task/<y>/`` form of
    one, each component read as a glob pattern. The components are folded **in order and the
    word is refused the moment the link is reached**: a ``..`` after it is taken by the kernel
    from the directory the link points to (``/proc/self/cwd/../.gemini`` is the parent of the
    working directory), not folded away lexically. A ``..`` before it is folded
    (``/proc/self/fd/../cwd``). The directory of a process is not one the guard can know."""
    if not word.startswith("/"):
        return False
    stack: list[str] = []
    for part in word.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if stack:
                stack.pop()
            continue
        stack.append(part)
        if len(stack) >= 3 and fnmatch.fnmatchcase("proc", stack[0]):
            if len(stack) == 3 and _stands_for_a_process_directory(stack[2]):
                return True
            if (
                len(stack) == 5
                and fnmatch.fnmatchcase("task", stack[2])
                and _stands_for_a_process_directory(stack[4])
            ):
                return True
    return False


def _could_be_inside(literal: str, roots: Sequence[str], dotglob: bool) -> bool:
    """Whether the relative path ``literal`` could lie inside a protected directory, were the
    line's working directory the one the guard cannot evaluate: its leading components, read as
    glob patterns, match the trailing components of a protected path (``.gemini``, or
    ``agy/.gemini``, or the state directory's last one or more). When the last component of the
    protected path is a generic word (:data:`GENERIC_NAMES`: ``state``, ``build``), at least its
    last two components have to match, so that an ordinary ``state/x`` is not taken for it."""
    if literal.startswith("/"):
        return False
    parts = [p for p in os.path.normpath(literal).split("/") if p and p != "."]
    for root in roots:
        names = [p for p in root.split("/") if p]
        if not names:
            continue
        shortest = 2 if names[-1] in GENERIC_NAMES and len(names) >= 2 else 1
        for length in range(shortest, len(names) + 1):
            if len(parts) >= length and all(
                _glob_matches_name(pattern, name, dotglob)
                for pattern, name in zip(parts, names[-length:], strict=False)
            ):
                return True
    return False


_SOURCE_FIRST = frozenset({"cp", "install", "ln", "rsync"})
_TARGET_DIRECTORY_OPTION = re.compile(r"-[A-Za-z]*t|--target-directory")
_ASSIGNMENT_WORD = re.compile(r"[A-Za-z_]\w*\+?=")
_GIT_OPTIONS_WITH_A_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


def _path_part(literal: str) -> str:
    """The path inside a word: what follows the ``=`` of ``--output=/x`` or ``of=/x``, or the
    value a short option has attached (``-o/x``); the word itself otherwise."""
    if literal.startswith("-"):
        if "=" in literal:
            return literal.split("=", 1)[1]
        if len(literal) > 2 and literal[2] in f"/.~{_UNKNOWN}" and not literal.startswith("--"):
            return literal[2:]
        return ""
    return literal.removeprefix("of=")


def _program(words: Sequence[_Word], indexes: Sequence[int]) -> int | None:
    """The position, in ``indexes``, of the command a simple command runs: past assignments,
    ``then`` / ``do`` and the like, and wrappers (``env``, ``sudo``, ``xargs``, ``command``) with
    their options, the values of those, and the positional arguments they take before the
    command; ``None`` when it runs none (a bare assignment)."""
    position = 0
    while position < len(indexes):
        literal = words[indexes[position]].literal
        name = os.path.basename(literal)
        if _ASSIGNMENT_WORD.match(literal) or name in STARTERS:
            position += 1
        elif name in WRAPPERS:
            values = WRAPPER_VALUE_OPTIONS.get(name, frozenset())
            positionals = WRAPPER_POSITIONALS.get(name, 0)
            position += 1
            while position < len(indexes):
                option = words[indexes[position]].literal
                if option.startswith("-"):
                    position += 2 if option in values else 1
                elif _ASSIGNMENT_WORD.match(option):
                    position += 1
                elif positionals:
                    positionals -= 1
                    position += 1
                else:
                    break
        else:
            return position
    return None


def _option_values(words: Sequence[_Word], tail: Sequence[int], names: frozenset[str]) -> set[int]:
    """The words of ``tail`` that are the value of one of the options ``names``: the word after
    ``--name`` or ``-n``, a ``--name=value``, or a short option with its value attached."""
    found: set[int] = set()
    for k, index in enumerate(tail):
        literal = words[index].literal
        if literal in names:
            if k + 1 < len(tail):
                found.add(tail[k + 1])
        elif any(literal.startswith(f"{n}=") for n in names if n.startswith("--")) or any(
            literal.startswith(n) and len(literal) > 2 and not n.startswith("--") for n in names
        ):
            found.add(index)
    return found


def _message_text(words: Sequence[_Word], tail: Sequence[int]) -> set[int]:
    """The words of a ``git`` command that are a message, not a place written: the value of
    ``-m`` / ``--message``, however it is attached (``-am msg``, ``-mmsg``, ``--message=msg``).
    The file a message is read from (``-F path``) is a path, and is judged as one."""
    text: set[int] = set()
    for k, index in enumerate(tail):
        literal = words[index].literal
        if literal in ("-m", "--message") or re.fullmatch(r"-[A-Za-z]*m", literal):
            if k + 1 < len(tail):
                text.add(tail[k + 1])
        elif literal.startswith("--message=") or (literal.startswith("-m") and len(literal) > 2):
            text.add(index)
    return text


def _git_only_reads(
    words: Sequence[_Word], tail: Sequence[int], runs_configured_text: bool
) -> bool:
    """Whether the ``git`` command whose words after it are ``tail`` only reads: a reading
    subcommand, with no ``-c`` or ``--config-env`` and no variable on the line that names a
    program ``git`` runs (a pager, an editor, an external diff)."""
    if runs_configured_text:
        return False
    operands: list[str] = []
    skip_next = False
    for index in tail:
        literal = words[index].literal
        if literal == "-c" or literal.startswith("--config-env"):
            return False
        if skip_next:
            skip_next = False
        elif literal in _GIT_OPTIONS_WITH_A_VALUE:
            skip_next = True
        elif not literal.startswith("-") or literal == "-v":
            operands.append(literal)
    if not operands:
        return False
    subcommand, rest = operands[0], operands[1:]
    if subcommand in GIT_READS:
        return True
    if subcommand in ("branch", "tag"):
        return not rest
    return subcommand == "remote" and rest in ([], ["-v"])


def _written(words: Sequence[_Word]) -> set[int]:
    """The indexes of the words a line writes to: the target of each ``>``, and the operands of
    each command that is not known to only read (:data:`READERS`, :data:`SYNTAX`, ``find``
    without an action, ``git`` with a reading subcommand and no configured program). Of ``cp``,
    ``install``, ``ln`` and ``rsync`` only the last operand (or the one after ``-t`` /
    ``--target-directory``) is written, the others are read; of ``dd`` only ``of=``; of every
    other command, ``mv`` included (it changes the directory it moves out of), each operand. A
    ``--option=path`` and an option with its path attached are operands, and so is the value of
    an option that names a file written (:data:`WRITING_OPTIONS`; ``git diff --output``). The
    message of a ``git`` command is text."""
    written = {index for index, word in enumerate(words) if word.redirect}
    runs_configured_text = any(CONFIGURED_TEXT.match(word.literal) for word in words)
    segments: dict[int, list[int]] = {}
    for index, word in enumerate(words):
        segments.setdefault(word.segment, []).append(index)
    for indexes in segments.values():
        position = _program(words, indexes)
        if position is None:
            continue
        name = os.path.basename(words[indexes[position]].literal)
        tail = indexes[position + 1 :]
        reads = name in READERS or name in SYNTAX
        reads = reads or (
            name == "find" and not any(FIND_ACTIONS.match(words[i].literal) for i in tail)
        )
        git_reads = name == "git" and _git_only_reads(words, tail, runs_configured_text)
        if reads or git_reads:
            options = WRITING_OPTIONS.get(name, frozenset())
            written.update(_option_values(words, tail, options))
            if git_reads:
                written.update(_option_values(words, tail, frozenset({"--output", "-o"})))
            continue
        text = _message_text(words, tail) if name == "git" else set()
        operands = [i for i in tail if i not in text and _path_part(words[i].literal)]
        if name == "dd":
            written.update(i for i in tail if words[i].literal.startswith("of="))
        elif name in _SOURCE_FIRST:
            into = [
                tail[k + 1]
                for k, i in enumerate(tail[:-1])
                if _TARGET_DIRECTORY_OPTION.fullmatch(words[i].literal)
            ]
            into += [i for i in tail if words[i].literal.startswith("--target-directory=")]
            written.update(into or operands[-1:])
            written.update(_option_values(words, tail, WRITING_OPTIONS.get(name, frozenset())))
        else:
            written.update(operands)
    return written


def _literal_after_an_expansion_names_protected(
    literal: str, roots: Sequence[str], dotglob: bool
) -> bool:
    """Whether a path that has an expansion the guard cannot evaluate has, from a component with
    some literal text onward, components that name a protected path (``$x/.gemini/s``,
    ``$x/.gem*/s``, ``$x/.gem$y/s``): whatever the expansion is, the path lands in one. An
    expansion inside a component reads as ``*``."""
    parts = literal.split("/")
    first = next((i for i, part in enumerate(parts) if _UNKNOWN in part), None)
    if first is None:
        return False
    for index in range(first, len(parts)):
        if not parts[index].replace(_UNKNOWN, ""):
            continue  # nothing but expansions: it matches any name, so it starts nothing
        tail = "/".join(parts[index:]).replace(_UNKNOWN, "*")
        # A component that begins with an expansion may be empty and the rest a dotfile's name.
        leading_dot_possible = dotglob or any(c.startswith(_UNKNOWN) for c in parts[index:])
        if _could_be_inside(tail, roots, leading_dot_possible):
            return True
    return False


_CHANGES_DIRECTORY = re.compile(r"(?:^|[;&|(\n{]|\b(?:then|do|else)\b)[ \t]*(?:cd|pushd|popd)\b")
_LAST_OR_CURRENT_DIRECTORY = re.compile(r"(?:(?<=\s)|^)~[+-](?=/|\s|$|[;&|)])")
_NAMES_THE_DIRECTORY_BEFORE = frozenset({"OLDPWD", "DIRSTACK"})


class _Standing:
    """What a variable the guard cannot evaluate may stand for: the home. A name does when the
    simple command that assigns, reads or loops over it (any bare use of the name) mentions the
    home (``~``, ``$HOME``, its path), ``/proc`` or a protected name (a pattern that matches one:
    ``.gemini``, ``.gem*``); so does ``$OLDPWD`` or ``$DIRSTACK`` on a line that changes
    directory. ``d=$(echo ~)/.gemini; touch $d/s`` and ``for d in ~; do touch $d/x; done`` are
    paths from the home, whatever the value turns out to be."""

    def __init__(
        self, text: str, home: str, leaves: Sequence[str], dotglob: bool, changes_directory: bool
    ) -> None:
        self._segments = re.split(r"[;&|\n]+|\b(?:do|then)\b", text)
        self._home, self._leaves, self._dotglob = home, leaves, dotglob
        self._changes_directory = changes_directory

    def mentions_the_home(self, segment: str) -> bool:
        if (self._home and self._home in segment) or any(
            sign in segment for sign in ("~", "$HOME", "${HOME", "/proc", _REASSIGNED_HOME)
        ):
            return True
        tokens = re.findall(r"[^\s/'\"=:;&|()<>$`,{}]+", segment)
        return any(
            _glob_matches_name(token, leaf, self._dotglob)
            for token in tokens
            for leaf in self._leaves
        )

    def stands_for_the_home(self, first_unknown: str) -> bool:
        if self.mentions_the_home(first_unknown):
            return True
        named = re.match(r"\$\{?([A-Za-z_]\w*)", first_unknown)
        if not named:
            return False
        name = named.group(1)
        if name in _NAMES_THE_DIRECTORY_BEFORE and self._changes_directory:
            return True
        bare = re.compile(rf"(?<![\w$])(?<!\$\{{){re.escape(name)}(?!\w)")
        return any(bare.search(seg) and self.mentions_the_home(seg) for seg in self._segments)


def _near_protected(
    word: _Word,
    bases: Sequence[str],
    roots: Sequence[str],
    standing: _Standing,
    dotglob: bool,
    unknown_directory: str,
) -> str | None:
    """Why the path ``word`` writes, which has an expansion the guard cannot evaluate, could land
    in or beside a protected path, or ``None``. It does when the expansion stands for the home
    (:class:`_Standing`), when literal components after it name a protected path
    (``$x/.gemini/s``), when it begins at ``/proc`` or in a directory above a protected one, and,
    for a relative path, when it begins in the home or above a protected path or in a directory
    the line changed to that the guard cannot evaluate."""
    first = word.first_unknown
    literal = _path_part(word.literal)
    where = (
        f"a shell command may not write through {first}: the guard cannot evaluate it, and the "
        "path it makes starts at the home, /proc or a directory above agy's config or the "
        "guard. Name the path literally (a literal path works), or set the variable on the "
        "same line (d=...; ... $d)"
    )
    if standing.stands_for_the_home(first):
        return where
    if _literal_after_an_expansion_names_protected(literal, roots, dotglob):
        return where
    prefix = literal.split(_UNKNOWN, 1)[0]
    if prefix.startswith("/"):
        near = prefix.startswith("/proc") or any(
            root.startswith(prefix) or prefix.startswith(root.rstrip("/") + "/") for root in roots
        )
        return where if near else None
    if unknown_directory:
        return (
            f"a shell command may not write {first}: the guard cannot evaluate the directory "
            f"this line cd's into ({unknown_directory}), so it cannot tell where the path "
            "lands. A literal cd works (cd /the/directory)"
        )
    for base in bases:
        if base == "/":
            continue
        start = os.path.normpath(os.path.join(base, prefix)) if prefix else base
        partial = bool(prefix) and not prefix.endswith("/")
        for root in roots:
            inside = start.startswith(root.rstrip("/") + "/") or start == root
            above = root.startswith(start if partial else start.rstrip("/") + "/")
            if inside or above:
                return where
    return None


_QUOTED_HEREDOC = re.compile(r"(?<!<)<<(-?)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\([A-Za-z_]\w*))")


@dataclasses.dataclass
class _Heredoc:
    """A quoted heredoc of a command line."""

    start: int
    """Where its ``<<`` is."""
    body_start: int
    body_end: int
    """Where its closing delimiter line starts: the body is ``text[body_start:body_end]``."""
    dash: bool
    """``<<-``: the body's lines may be indented with tabs."""


def _quoted_heredocs(text: str) -> list[_Heredoc]:
    """The quoted heredocs of ``text`` (``<<'EOF'``, ``<<"EOF"``, ``<<\\EOF``, ``<<-'EOF'``) that
    have a closing delimiter line; an unterminated one is left out."""
    found: list[_Heredoc] = []
    last = 0
    for match in _QUOTED_HEREDOC.finditer(text):
        if match.start() < last:
            continue
        delimiter = match.group(2) or match.group(3) or match.group(4)
        line_end = text.find("\n", match.end())
        if line_end < 0:
            continue
        indent = "[\t]*" if match.group(1) else ""  # <<- lets the delimiter line start with tabs
        closing = re.compile("^" + indent + re.escape(delimiter) + "[ \t]*$", re.MULTILINE).search(
            text, line_end + 1
        )
        if closing is None:
            continue
        found.append(_Heredoc(match.start(), line_end + 1, closing.start(), bool(match.group(1))))
        last = closing.start()
    return found


def _without_quoted_heredocs(text: str) -> str:
    """``text`` without the bodies of its quoted heredocs (``<<'EOF'``, ``<<"EOF"``, ``<<\\EOF``,
    ``<<-'EOF'``): the shell expands nothing in one, so what it says (``$HOME``, ``~``,
    ``$(...)``) is data. The command line around it, and the delimiter lines, stay. The name
    checks still read the whole text, and a heredoc fed to a shell is judged as a script
    (:func:`_shell_heredocs`)."""
    out: list[str] = []
    last = 0
    for heredoc in _quoted_heredocs(text):
        out.append(text[last : heredoc.body_start])
        last = heredoc.body_end
    out.append(text[last:])
    return "".join(out)


def _line_runs_a_shell(text: str) -> bool:
    """Whether any simple command of ``text`` is a shell (:data:`SHELLS`, or ``busybox sh``),
    past assignments and wrappers, found with the lexer over the whole text so that a separator
    inside quotes (``X="a;b" bash``) cannot hide it."""
    words = _Lexer(text).words()
    segments: dict[int, list[int]] = {}
    for index, word in enumerate(words):
        segments.setdefault(word.segment, []).append(index)
    for indexes in segments.values():
        position = _program(words, indexes)
        if position is None:
            continue
        name = os.path.basename(words[indexes[position]].literal)
        following = words[indexes[position + 1]].literal if position + 1 < len(indexes) else ""
        if name in SHELLS or (name == "busybox" and following in SHELLS):
            return True
    return False


def _shell_heredocs(text: str) -> list[tuple[int, str]]:
    """The quoted heredocs of ``text``, each as where it starts and its body, when any command of
    the line is a shell: the body may be what that shell runs (``sh <<'EOF'``, ``cat <<'EOF' |
    sh``, ``cat <<'EOF' > s.sh && bash s.sh``), so it is judged as a script. With no shell on the
    line a quoted heredoc is data."""
    heredocs = _quoted_heredocs(text)
    if not heredocs or not _line_runs_a_shell(_without_quoted_heredocs(text)):
        return []
    found: list[tuple[int, str]] = []
    for heredoc in heredocs:
        body = text[heredoc.body_start : heredoc.body_end]
        if heredoc.dash:
            body = "\n".join(line.lstrip("\t") for line in body.split("\n"))
        found.append((heredoc.start, body))
    return found


def _closing_parenthesis(text: str, start: int) -> int:
    """The index of the ``)`` that closes the ``(`` just before ``start`` (the end of the text if
    it is not closed), reading quotes and escapes."""
    depth, quote, i, n = 1, "", start, len(text)
    while i < n:
        char = text[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _substitutions(text: str) -> list[tuple[int, str]]:
    """The command lines inside ``text``'s ``$(...)``, backticks and ``<(...)`` / ``>(...)``, each
    with where it starts: the outermost ones (the nested ones are found in the body). An
    arithmetic ``$(( ))`` is not one, and nothing in single quotes is."""
    found: list[tuple[int, str]] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        char = text[i]
        if char == "\\" and quote != "'":
            i += 2
        elif quote == "'":
            quote = "" if char == "'" else quote
            i += 1
        elif char == "'" and not quote:
            quote = "'"
            i += 1
        elif char == '"':
            quote = "" if quote == '"' else '"'
            i += 1
        elif char == "$" and text[i + 1 : i + 2] == "(":
            end = _closing_parenthesis(text, i + 2)
            if text[i + 2 : i + 3] != "(":  # $(( is arithmetic
                found.append((i, text[i + 2 : end]))
            i = end + 1
        elif char == "`":
            end = i + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            found.append((i, text[i + 1 : end]))
            i = end + 1
        elif char in "<>" and not quote and text[i + 1 : i + 2] == "(":
            end = _closing_parenthesis(text, i + 2)
            found.append((i, text[i + 2 : end]))
            i = end + 1
        else:
            i += 1
    return found


def _directory_changes_before(prefix: str) -> str:
    """The ``cd`` / ``pushd`` / ``popd`` commands of ``prefix`` as a line of their own, so that a
    command line inside a substitution is judged from the directory the outer line has reached."""
    changes = [
        m.group("command") + m.group("rest")
        for m in _CD_COMMAND.finditer(prefix)
        if m.end() < len(prefix)  # the ``cd`` whose argument holds the substitution has not run
    ]
    return "".join(f"{change.strip()}; " for change in changes)


CDPATH_MENTION = re.compile(r"CDPATH(?:\+?=|\Z)")
"""A word that assigns ``CDPATH`` or is its name (``read CDPATH``, ``declare -x CDPATH``,
``printf -v CDPATH``, ``for CDPATH in``): any mention sets it, as far as the guard can tell."""


def _searched_through_cdpath(target: str) -> bool:
    """Whether bash looks for the ``cd`` target in the directories of ``CDPATH``: a relative one
    that is not ``.``, ``..`` or begins with ``./`` or ``../``."""
    return bool(target) and not target.startswith(("/", "./", "../")) and target not in (".", "..")


def _target_could_be_protected(literal: str, roots: Sequence[str], dotglob: bool) -> bool:
    """Whether a directory the guard cannot evaluate (``$H/.gemini``, ``/srv/run/$(echo
    state)``) could be, or be inside, a protected path: literal components after an expansion
    name one, or an absolute path whose components, an expansion reading as ``*``, match the
    protected path's own. ``/srv/run/$(echo other)`` cannot be told from ``/srv/run/$(echo
    state)``, and a path that starts with an expansion (``$(git rev-parse --show-toplevel)/b``)
    has no anchor, so only the literal components after it count."""
    if _literal_after_an_expansion_names_protected(literal, roots, dotglob):
        return True
    if not literal.startswith("/"):
        return False
    leading_dot = dotglob or any(c.startswith(_UNKNOWN) for c in literal.split("/"))
    return _glob_names_protected(literal.replace(_UNKNOWN, "*"), "/", roots, leading_dot)


def _unevaluable_reason(
    text: str, bases: Sequence[str], roots: Sequence[str], home: str, leaves: Sequence[str]
) -> str | None:
    """Why ``text`` writes through an expansion the guard cannot evaluate, or ``None``.

    ``echo x > $(echo ~)/.gemini/s`` names a protected path only once the shell has expanded
    it, which the guard does not do. Only a **written** place is judged (:func:`_written`: the
    target of a ``>``, the operands of a writer that are written; a read such as
    ``cat /proc/$PID/status`` or the source of a ``cp`` is not), and an expansion it cannot
    evaluate there is a deny only when the path **starts near a protected one**
    (:func:`_near_protected`). ``cp "$src" dst/``, ``rm -f "$tmp"``, ``echo hi > $OUT`` and
    ``touch $f`` from the workspace pass, as does the same expansion as text. After a ``cd`` (or
    ``-C`` / ``--chdir``) to a place the guard cannot evaluate, a written **literal** relative
    path that could lie inside a protected directory is refused too
    (:func:`_could_be_inside`). A simple assignment earlier on the line is carried into the words
    that use it first (:func:`_evaluated`), so ``d=.gemini; echo x > ~/$d/s`` is judged by what
    it writes, not by suspicion.
    """
    text = _without_quoted_heredocs(text)
    words = _Lexer(text).words()
    written = _written(words)
    dotglob = "dotglob" in text
    standing = _Standing(
        text,
        home,
        leaves,
        dotglob,
        bool(_CHANGES_DIRECTORY.search(text)) or any(w.follows_directory_change for w in words),
    )
    unknown_directory = ""  # the directory an earlier word changed to, which cannot be evaluated
    inside_cd = ""  # such a directory that could be inside a protected path
    cdpath_set = False
    for index, word in enumerate(words):
        if CDPATH_MENTION.match(word.literal):
            cdpath_set = True
        if index in written:
            if inside_cd:
                return (
                    f"a shell command may not write after cd {inside_cd}: the guard cannot "
                    "evaluate that directory and it could be inside agy's config or the guard, "
                    "so no write that follows is judged safe. A literal cd works "
                    "(cd /the/directory)"
                )
            if word.unknown:
                reason = _near_protected(word, bases, roots, standing, dotglob, unknown_directory)
                if reason:
                    return reason
            elif unknown_directory and _could_be_inside(_path_part(word.literal), roots, dotglob):
                return (
                    f"a shell command may not write {word.literal}: the guard cannot evaluate "
                    f"the directory this line cd's into ({unknown_directory}), and a path that "
                    "starts so could be inside agy's config or the guard. A literal cd works "
                    "(cd /the/directory)"
                )
        if word.unknown and (
            word.follows_directory_change or re.match(r"(?:-C|--chdir=|--directory=)", word.literal)
        ):
            unknown_directory = unknown_directory or word.first_unknown
            if not inside_cd and _target_could_be_protected(
                _path_part(word.literal), roots, dotglob or "dotglob" in text
            ):
                inside_cd = word.first_unknown
        elif word.after_cd and cdpath_set and _searched_through_cdpath(word.literal):
            # ``CDPATH=$HOME cd .gemini``: bash looks for a relative target in each directory of
            # CDPATH, so it is not the directory of that name here, and is read as one the
            # guard cannot evaluate.
            target = f"{word.literal} (CDPATH is set on the line)"
            unknown_directory = unknown_directory or target
            if not inside_cd and _target_could_be_protected(
                f"{_UNKNOWN}/{word.literal}", roots, dotglob or "dotglob" in text
            ):
                inside_cd = target
    return None


def _flat(command: str, home: str, cwd: str = "") -> str:
    """A command line with what hides a name taken out: ``$HOME`` and ``~`` replaced,
    and quotes, backslashes and backticks removed (``.ag"ents"`` is ``.agents``)."""
    text = _with_home(command.replace("\\\n", ""), home, cwd)
    return re.sub(r"[\\'\"`]", "", text)


def _first_group(text: str) -> tuple[int, int, list[str]] | None:
    """The first ``{a,b,...}`` of ``text`` that bash expands: where it starts and ends and its
    alternatives. A group with no comma at its own level (``{a}``) is not one."""
    for start, char in enumerate(text):
        if char != "{":
            continue
        depth, last = 0, start + 1
        parts: list[str] = []
        for index in range(start, len(text)):
            current = text[index]
            if current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    if parts:
                        return start, index, [*parts, text[last:index]]
                    break
            elif current == "," and depth == 1:
                parts.append(text[last:index])
                last = index + 1
    return None


def _braces(word: str) -> list[str] | None:
    """The words bash makes of ``word`` by brace expansion (``~/{.gemini,x}`` is two), or
    ``None`` when there would be more than :data:`BRACE_LIMIT` of them."""
    pending, done = [word], []
    while pending:
        current = pending.pop()
        group = _first_group(current)
        if group is None:
            done.append(current)
        else:
            start, end, parts = group
            pending.extend(current[:start] + part + current[end + 1 :] for part in parts)
        if len(pending) + len(done) > BRACE_LIMIT:
            return None
    return done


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


def _words(flat: str) -> list[str] | None:
    """The words a flattened command line names, after brace expansion and with commas split
    (a comma outside a brace expression is a list in an option: ``--paths=a,b``); ``None``
    when a brace expression makes more words than :data:`BRACE_LIMIT`."""
    words: list[str] = []
    for word in (w for w in re.split(r"[\s;|&()<>=:]+", flat) if w):
        alternatives = _braces(word)
        if alternatives is None:
            return None
        for alternative in alternatives:
            words.extend(piece for piece in alternative.split(",") if piece)
    return words


_COMMAND_START = r"(?:^|[;&|(\n{]|\b(?:then|do|else|elif|if|while|until)\b)"
_CD_COMMAND = re.compile(
    _COMMAND_START
    + r"[ \t]*(?:(?:builtin|command|exec)[ \t]+)?(?P<command>cd|pushd|popd)\b(?P<rest>[^;&|()\n]*)"
)
_DIRECTORY_OPTION = re.compile(
    r"(?<!\S)(?:-C|--chdir|--directory)(?:=|[ \t]+)?(?P<dir>[^\s;&|()<>]+)"
)


def _directories(text: str, cwd: str, home: str) -> list[str]:
    """The one tracker of the directories a relative path in the line is taken from: the working
    directory, then each ``cd`` / ``pushd`` target in turn **from the directory the one before
    it left** (``cd ~/x; cd ..`` is the home), the home for a ``cd`` with no argument, ``cd -`` or
    ``popd`` (where the previous directory is not known), and the directory of each ``-C``,
    ``--chdir`` or ``--directory`` option, which applies to its command and does not move on.
    A target the guard cannot evaluate is not a directory here: the checks that need one
    (:func:`_could_be_inside`) read the line's words instead."""
    current = os.path.realpath(cwd or "/")
    found = [current]
    events = sorted(
        [*_CD_COMMAND.finditer(text), *_DIRECTORY_OPTION.finditer(text)], key=lambda m: m.start()
    )
    for match in events:
        if match.re is _DIRECTORY_OPTION:
            found.append(_absolute(match.group("dir").strip("'\""), current, home))
            continue
        arguments = [a for a in match.group("rest").split() if a == "-" or not a.startswith("-")]
        if match.group("command") == "popd" or not arguments or arguments[0] == "-":
            if home:
                current = os.path.realpath(home)
                found.append(current)
        else:
            current = _absolute(arguments[0].strip("'\""), current, home)
            found.append(current)
    return list(dict.fromkeys(found))


def _names_under(word: str, base: str, real_roots: Sequence[str], home: str) -> bool:
    """Whether ``word``, taken from ``base``, is or leads into a protected path."""
    if "/" in word or GLOB_CHARS.search(word):
        return any(
            _under_real(_absolute(candidate, base, home), real_roots)
            for candidate in _expansions(word, base)
        )
    # A bare name (``.gemini``, the state directory's own name) is a path once the working
    # directory is its parent; a symlink of that name is followed.
    path = os.path.normpath(os.path.join(base, word))
    if _under_real(path, real_roots):
        return True
    return os.path.islink(path) and _under_real(os.path.realpath(path), real_roots)


NAMES_REASON = "a shell command may not name the worker's guard or agy's config"


_ESCAPES = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r",
    "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}  # fmt: skip
_NUMERIC_ESCAPE = re.compile(r"[0-7]{1,3}|x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|U[0-9A-Fa-f]{1,8}")


def _decode_ansi_c(command: str) -> str | None:
    """``command`` with each ``$'...'`` string replaced by what it spells, in single quotes, and
    each ``$"..."`` by the ``"..."`` it translates (the guard reads the untranslated text); or
    ``None`` when a string cannot be decoded (it is not closed, an escape has no digits, or it
    spells a NUL, which ends the string in bash). Strings inside other quotes are left alone."""
    out: list[str] = []
    i, n, quote = 0, len(command), ""
    while i < n:
        char = command[i]
        if char == "\\" and quote != "'" and i + 1 < n:
            out.append(command[i : i + 2])
            i += 2
        elif quote:
            quote = "" if char == quote else quote
            out.append(char)
            i += 1
        elif char == "$" and command[i + 1 : i + 2] == '"':
            out.append('"')
            quote = '"'
            i += 2
        elif char == "$" and command[i + 1 : i + 2] == "'":
            decoded = _decode_one_ansi_c(command, i + 2)
            if decoded is None:
                return None
            text, i = decoded
            out.append("'" + text.replace("'", "'\\''") + "'")
        else:
            quote = char if char in "'\"" else ""
            out.append(char)
            i += 1
    return "".join(out)


def _decode_one_ansi_c(command: str, start: int) -> tuple[str, int] | None:
    """The text of the ANSI-C string whose body starts at ``start`` and the index after its
    closing quote, or ``None``."""
    text: list[str] = []
    i, n = start, len(command)
    while i < n:
        char = command[i]
        if char == "'":
            return "".join(text), i + 1
        if char != "\\":
            text.append(char)
            i += 1
            continue
        escape = command[i + 1 : i + 2]
        numeric = _NUMERIC_ESCAPE.match(command, i + 1)
        if numeric:
            body = numeric.group(0)
            digits = int(body[1:], 16) if body[0] in "xuU" else int(body, 8)
            if digits == 0 or digits > 0x10FFFF:
                return None  # a NUL ends the string in bash; a code point past Unicode is no text
            text.append(chr(digits % 256) if body[0] not in "uU" else chr(digits))
            i = numeric.end()
        elif escape in _ESCAPES:
            text.append(_ESCAPES[escape])
            i += 2
        elif escape in ("x", "u", "U", "c", ""):
            return None  # an escape with no digits, or one the guard does not decode
        else:
            text.append("\\" + escape)  # bash keeps an unknown escape as it is
            i += 2
    return None


def _too_many_directory_changes(command: str) -> bool:
    """Whether the line changes directory (``cd``, ``pushd``, ``popd``, ``-C``) more often than
    :data:`MAX_DIRECTORY_CHANGES`: each adds a directory every word is judged from, so a line of
    hundreds would run out of the hook's time budget, where a refusal at once is cheaper."""
    count = len(_CD_COMMAND.findall(command)) + len(_DIRECTORY_OPTION.findall(command))
    return count > MAX_DIRECTORY_CHANGES


def protected_reason(command: str, cwd: str, config: GuardConfig) -> str | None:
    """Why a shell command line is refused for naming a protected path, or ``None``.

    Defence in depth: the line is read through ANSI-C strings (decoded), the simple assignments
    it makes (``d=.gemini; ... ~/$d/s``; a line that assigns ``HOME`` is read with ``~`` as the
    configured home and as the new one), ``~``, ``~user``, ``$HOME``, brace expansion,
    quote-splitting, ``..`` from the working directory, globs read as patterns (a file that does
    not exist yet is named by ``~/.gemin?/s``), ``$PWD``, and bare names taken from the working
    directory or from a directory the line ``cd``s to (or ``-C``/``--chdir``s to). A
    ``/proc/<pid>/cwd`` or ``root`` path in any spelling and any position, and an expansion it
    cannot evaluate in a written path that starts near a protected one, are refused
    (:func:`_unevaluable_reason`); every such reason names the expansion and says a literal path
    works. A line too complex to judge in the hook's time budget is denied by the alarm
    (:func:`main`), and one with too many directory changes at once. What a script it runs will
    do is not known.
    """
    decoded = _decode_ansi_c(command)
    if decoded is None:
        return (
            "a shell command may not use an ANSI-C string ($'...') the guard cannot decode "
            "(unterminated, an escape with no digits, or a NUL): write the word out plainly"
        )
    if _too_many_directory_changes(decoded):
        return (
            f"a shell command with more than {MAX_DIRECTORY_CHANGES} cd/pushd/popd/-C is too many "
            "directory changes for the guard to follow: split it"
        )
    for text in _evaluated(decoded):
        if reason := _reason_for(text, cwd, config, 0):
            return reason
    return None


def _reason_for(command: str, cwd: str, config: GuardConfig, depth: int) -> str | None:
    """:func:`protected_reason` for one reading of the line (its assignments already carried in),
    and then for the command line inside each of its ``$(...)``, backticks and ``<(...)`` /
    ``>(...)`` (``depth`` levels down; past :data:`MAX_SUBSTITUTION_DEPTH` the line is refused),
    judged from the directory the outer line had reached."""
    if depth > MAX_SUBSTITUTION_DEPTH:
        return (
            f"a shell command has command substitutions nested more than {MAX_SUBSTITUTION_DEPTH} "
            "deep, too many for the guard to follow: split it"
        )
    if reason := _reason_of_one_line(command, cwd, config):
        return reason
    blanked = _without_quoted_heredocs(command)
    for start, body in _substitutions(blanked):
        nested = _directory_changes_before(blanked[:start]) + body
        if reason := _reason_for(nested, cwd, config, depth + 1):
            return reason
    for start, body in _shell_heredocs(command):
        nested = _directory_changes_before(command[:start]) + body
        if reason := _reason_for(nested, cwd, config, depth + 1):
            return reason
    return None


def _reason_of_one_line(command: str, cwd: str, config: GuardConfig) -> str | None:
    """The refusal of the words of one command line, with no look into its substitutions."""
    if _CHANGES_DIRECTORY.search(command):
        # ~+ and ~- are the directories the line has moved to and from: not the working directory.
        command = _LAST_OR_CURRENT_DIRECTORY.sub("$OLDPWD", command)
    flat = _flat(command, config.home, cwd)
    if any(marker in flat for marker in SELF_PROTECTION_MARKERS):
        return NAMES_REASON
    roots = [r for r in config.protected if r]
    for root in roots:
        if root in flat or os.path.realpath(root) in flat:
            return NAMES_REASON
    words = _words(flat)
    if words is None:
        return "a shell command's brace expressions make more words than the guard can judge"
    real_roots = _real(roots)
    bases = _directories(flat, cwd, config.home)
    for word in words:
        if _names_a_proc_link(word):
            return (
                f"a shell command may not name {word}: a /proc/<pid>/cwd or root path stands for "
                "a directory the guard cannot know. A literal path works"
            )
    if any(
        previous in DIRECTORY_CHANGES and os.path.normpath(word).startswith("/proc")
        for previous, word in itertools.pairwise(words)
    ):
        return "a shell command may not change directory into /proc: a literal path works"
    all_roots = [*roots, *real_roots]
    leaves = [r.rstrip("/").rsplit("/", 1)[-1] for r in roots]
    leaves = [name for name in leaves if name and name not in GENERIC_NAMES]
    homed = _with_home(command, config.home, cwd)
    for base in bases if "$PWD" in homed or "${PWD}" in homed else [""]:
        text = homed.replace("${PWD}", base).replace("$PWD", base) if base else homed
        if reason := _unevaluable_reason(
            text, _directories(text, cwd, config.home), all_roots, config.home, leaves
        ):
            return reason  # before the names: it says what could not be evaluated
    # $PWD is the working directory, or the directory of a ``cd``: read once for each.
    words = [
        w.replace("${PWD}", base).replace("$PWD", base) if "$PWD" in w or "${PWD}" in w else w
        for w in words
        for base in (bases if "$PWD" in w or "${PWD}" in w else [""])
    ]
    dotglob = "dotglob" in flat
    if any(_names_under(word, base, real_roots, config.home) for word in words for base in bases):
        return NAMES_REASON
    if any(
        _glob_names_protected(word, base, all_roots, dotglob) for word in words for base in bases
    ):
        return NAMES_REASON
    if _links_to_an_ancestor(flat, bases, real_roots, config.home):
        return (
            "a shell command may not link the home or a directory above agy's config or the "
            "guard: a link to it names them afterwards. A literal path works"
        )
    return None


def _is_symbolic(flags: Sequence[str]) -> bool:
    """Whether the options of a ``cp`` or ``ln`` make symbolic links (``-s``, ``-rs``)."""
    return any(
        f == "--symbolic-link" or (f.startswith("-") and not f.startswith("--") and "s" in f)
        for f in flags
    )


def _links_to_an_ancestor(
    flat: str, bases: Sequence[str], real_roots: Sequence[str], home: str
) -> bool:
    """Whether a link is made to the home, or to any directory above a protected path.

    ``ln -s ~ /tmp/h && echo x > /tmp/h/.gemini/s`` names no protected path: the link does, once
    it exists. So a ``ln`` (or a symbolic ``cp``) whose operands include a directory that holds a
    protected path is denied, wherever the link is put.
    """
    for segment in re.split(r"[;|&\n]+", flat):
        words = segment.split()
        for index, word in enumerate(words):
            if not LINKING.search(word):
                continue
            flags = [w for w in words[index + 1 :] if w.startswith("-")]
            if word.endswith("cp") and not _is_symbolic(flags):
                continue
            for operand in (w for w in words[index + 1 :] if not w.startswith("-")):
                for base in bases:
                    target = _absolute(operand, base, home)
                    if any(
                        r == target or r.startswith(target.rstrip("/") + "/") for r in real_roots
                    ):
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
    if (name in WRITE_TOOLS or name in READ_TOOLS or name == SHELL_TOOL) and not isinstance(
        raw_args, dict
    ):
        return Decision(
            False,
            f"{name} was called without an argument object, so the guard cannot tell what it does",
        )

    protected = [r for r in config.protected if r]
    if name in WRITE_TOOLS:
        unknown_write = sorted(
            key
            for key in args
            if not (key in WRITE_VALUE_ARGS or TEXT_KEY.search(key) or PATH_KEY.search(key))
        )
        if unknown_write:
            return Decision(
                False,
                f"{name} was called with argument(s) {', '.join(map(repr, unknown_write))} that "
                "the guard does not know, so it cannot tell what they write",
            )
        written = _path_args(args)
        if not written:
            return Decision(
                False, f"{name} names no path the guard can read, so it cannot tell what it writes"
            )
        for text in written:
            path = _absolute(text, cwd, config.home)
            if _under(path, protected):
                return Decision(False, f"{name} may not write {path}: it holds the worker's guard")
            lexical = _lexical(text, cwd, config.home)
            if "hooks.json" in (os.path.basename(path), os.path.basename(lexical)):
                return Decision(False, f"{name} may not write {lexical}: a hooks file")
            if _through_a_linked_agents(lexical):
                return Decision(
                    False, f"{name} may not write {lexical}: .agents on its way is a symlink"
                )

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
        if reason := protected_reason(command, cwd, config):
            return Decision(False, reason)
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


SELF_TEST_RETRY_S = 30.0
"""How long a failed self-test is believed. A pass is kept for as long as what it was run
with is unchanged; a failure may be the machine being busy or a path not there yet, so it is
asked again soon, and not for every dispatch."""

_SELF_TEST_CACHE: dict[tuple[str, str, str], tuple[str | None, float]] = {}


def _fingerprint(path: str) -> str:
    """What identifies the program at ``path`` without reading it: its real path, inode, size
    and modification time. An interpreter replaced at the same path has another one, so a
    verdict reached with the old is not taken for the new."""
    if not path:
        return ""
    try:
        real = os.path.realpath(path)
        info = os.stat(real)
    except OSError:
        return f"{path}:missing"
    return f"{real}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def _shell_payload(command: str) -> dict[str, Any]:
    return {"toolCall": {"id": "self-test", "name": SHELL_TOOL, "args": {"CommandLine": command}}}


def self_test(
    git_guard: str,
    *,
    bash: str = "/bin/bash",
    python: str = "",
    run: Runner = subprocess.run,
) -> str | None:
    """Why the operator's guard does not work as the adapter needs, or ``None``.

    One benign command must be allowed and one forbidden command denied, so a guard
    that is broken in either direction fails: one that denies everything would stop
    every worker, and one that allows everything would gate nothing. It is run with the
    ``bash`` and the ``python`` the hook will use. A pass is kept per content hash of the
    script and per identity of ``bash`` and ``python`` (:func:`_fingerprint`: real path, inode,
    size and time, so one replaced at the same path is asked again, and the check is not
    repeated for every dispatch); a failure is kept for :data:`SELF_TEST_RETRY_S` only, since a
    timeout or an interpreter that is not installed yet is not the script's verdict.
    """
    digest = content_hash(git_guard)
    if not digest:
        return f"the git guard {git_guard} cannot be read"
    key = (digest, _fingerprint(bash), _fingerprint(python))
    kept = _SELF_TEST_CACHE.get(key)
    if kept is not None and (kept[0] is None or time.monotonic() - kept[1] < SELF_TEST_RETRY_S):
        return kept[0]
    config = GuardConfig(
        allowed_tools=frozenset({SHELL_TOOL}),
        protected=(),
        bash=bash,
        git_guard=git_guard,
        hook_python=python,
    )
    benign = decide(_shell_payload("git status"), config, run=run)
    forbidden = decide(_shell_payload("git push --force origin main"), config, run=run)
    problem: str | None = None
    if not benign.allow:
        problem = f"the git guard denied a harmless command (git status): {benign.reason}"
    elif forbidden.allow:
        problem = "the git guard allowed a forbidden command (a force-push)"
    _SELF_TEST_CACHE[key] = (problem, time.monotonic())
    return problem


if __name__ == "__main__":  # pragma: no cover - exercised through the hook command in test_agy_root
    print(main(sys.argv[1:], sys.stdin.read()))
