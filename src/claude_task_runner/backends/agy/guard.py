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
import glob
import hashlib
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

UNREADABLE_QUOTING = re.compile(r"\$['\"]")
"""``$'...'`` (ANSI-C quoting: ``$'\\056gemini'`` is ``.gemini``) and ``$"..."``: what a word
spells is not in the text, and the guard does not decode it, so a command that has one is
denied."""

UNPARSED_EXPANSION = re.compile(r"\$\{(?!\w+\})")
"""A ``${...}`` that is not a plain ``${name}``: ``${HOME:-/x}``, ``${HOME%/}``, ``${!x}``. Only
``$HOME`` and ``${HOME}`` are expanded, and the guard cannot evaluate an operator, so a
command that has one is denied."""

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

WRITERS = frozenset(
    {
        "tee", "cp", "mv", "ln", "install", "dd", "touch", "truncate", "rm", "rmdir", "mkdir",
        "chmod", "chown", "rsync", "tar", "patch", "unzip",
    }
)  # fmt: skip
"""Commands whose arguments are places they write to or remove: a word with an expansion the
guard cannot evaluate among their arguments is a deny (``tee $f``), as is the target of a
redirection (``> $f``) and any word that is a path (``$d/x``)."""

DIRECTORY_CHANGES = frozenset({"cd", "pushd", "-C", "--chdir", "--directory"})
"""Words after which the next one is a directory the rest of the line works from. The ones that
are options (``env -C``, ``make -C``, ``git -C``, ``tar -C``) are read as a ``cd``."""

PROC_ROOT = re.compile(r"/proc/[^\s/]+/(?:task/[^\s/]+/)?(?:cwd|root)\b")
"""``/proc/self/cwd`` and the like name the directory of a process, which the guard cannot know:
``cd ~ && echo x > /proc/self/cwd/.gemini/s`` writes to a protected path through none of its
names. Any such path is a deny."""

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
    redirect: bool
    """It is the target of a ``>`` redirection."""
    after_writer: bool
    """A word of :data:`WRITERS` comes before it in the same simple command."""


_UNKNOWN = "\x00"
_SEPARATORS = ";|&\n"
_REDIRECTS_AND_GROUPS = "<>()"
_KNOWN_NAMES = frozenset({"HOME", "PWD"})
_SPECIAL_PARAMETERS = "@*#?!$-0123456789"


class _Lexer:
    """Cuts a command line into words with the little of shell syntax the guard needs: quotes,
    escapes, ``$(...)``, backticks, ``$name`` / ``${name}``, separators and ``>``. It does not
    run or parse anything else, and reads what is inside ``$(...)`` as one unknown."""

    def __init__(self, command: str) -> None:
        self._text = command
        self._words: list[_Word] = []
        self._literal: list[str] = []
        self._unknown = False
        self._open = False
        self._redirect_next = False
        self._redirect_this = False
        self._writer_in_segment = False

    def _expansion(self, start: int) -> int:
        """Read the expansion at ``start`` (a ``$`` or a backtick); the index after it."""
        text, n = self._text, len(self._text)
        self._open = True
        if text[start] == "`":
            self._unknown = True
            self._literal.append(_UNKNOWN)
            end = start + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            return min(end + 1, n)
        after = text[start + 1 : start + 2]
        if after == "(":
            self._unknown = True
            self._literal.append(_UNKNOWN)
            depth, end = 0, start + 1
            while end < n:
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                end += 1
                if depth == 0:
                    break
            return end
        if after == "{":
            close = text.find("}", start)
            close = n - 1 if close < 0 else close
            if text[start + 2 : close] not in _KNOWN_NAMES:
                self._unknown = True
                self._literal.append(_UNKNOWN)
            return close + 1
        match = re.compile(r"[A-Za-z_]\w*").match(text, start + 1)
        if match:
            if match.group(0) not in _KNOWN_NAMES:
                self._unknown = True
                self._literal.append(_UNKNOWN)
            return match.end()
        if after and after in _SPECIAL_PARAMETERS:
            self._unknown = True
            self._literal.append(_UNKNOWN)
            return start + 2
        self._literal.append("$")
        return start + 1

    def _end_word(self) -> None:
        if not self._open:
            return
        literal = "".join(self._literal)
        self._words.append(
            _Word(literal, self._unknown, self._redirect_this, self._writer_in_segment)
        )
        if os.path.basename(literal) in WRITERS:
            self._writer_in_segment = True
        self._literal, self._unknown, self._open, self._redirect_this = [], False, False, False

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
            elif char in "'\"":
                quote, self._open = char, True
                i += 1
            elif char.isspace() or char in _SEPARATORS or char in _REDIRECTS_AND_GROUPS:
                self._end_word()
                if char in _SEPARATORS:
                    self._writer_in_segment = False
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


def _unevaluable_in_a_path(command: str) -> bool:
    """Whether ``command`` has an expansion the guard cannot evaluate where a path is written.

    ``d=.gemini; echo x > ~/$d/s``, ``echo x > $(echo ~)/.gemini/s`` and ``~/${x}ini/s`` name a
    protected path only once the shell has expanded them, which the guard does not do. The
    position decides: the target of a ``>``, a word that is a path (it starts with ``/``, ``.``,
    ``~`` or the expansion itself, has a ``/`` and no blank), and an argument of a command in
    :data:`WRITERS` are places, and an expansion in one is a deny. An expansion in a word that is
    none of these (``for f in *.py; do echo $f; done``, ``git commit -m "$(cat <<EOF ...)"``,
    ``sed "s/$a/$b/"``, ``build/$name``) is left alone: a relative path that starts with a letter
    can only reach a protected directory from one the line has changed to, which is read above. A directory that a ``cd``, ``pushd`` or
    ``-C`` / ``--chdir`` goes to is a place too, when the line also writes: what follows is
    taken from it.
    """
    if PROC_ROOT.search(command):
        return True
    words = _Lexer(command).words()
    writes = any(w.redirect or os.path.basename(w.literal) in WRITERS for w in words)
    previous = ""
    for word in words:
        if word.unknown:
            literal = word.literal
            is_path = (
                "/" in literal
                and not any(c.isspace() for c in literal)
                and literal[0] in f"/.~{_UNKNOWN}"
            )
            if word.redirect or word.after_writer or is_path:
                return True
            attached = re.match(r"(?:-C|--chdir=|--directory=)", word.literal)
            if (previous in DIRECTORY_CHANGES or attached) and writes:
                return True
        previous = word.literal
    return False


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


def _bases(words: Sequence[str], cwd: str, home: str) -> list[str]:
    """The directories a bare name in the command may be taken from: the working directory
    and, for each ``cd`` or ``pushd``, the home (a ``cd`` with no argument) and the word after
    it. A word after a ``cd`` that is a command (``cd && rm``) only adds a directory that is
    not there. ``-C <dir>``, ``--chdir <dir>`` and ``--directory <dir>`` (``env``, ``make``,
    ``git``, ``tar``) are read as a ``cd <dir>``."""
    bases = [os.path.realpath(cwd or "/")]
    for index, word in enumerate(words):
        if word.startswith("-C") and not word.startswith("--") and len(word) > 2:
            bases.append(_absolute(word[2:], cwd, home))  # -C/tmp, as a ``cd /tmp``
        elif word in ("-C", "--chdir", "--directory") and index + 1 < len(words):
            bases.append(_absolute(words[index + 1], cwd, home))
        if word not in ("cd", "pushd"):
            continue
        if home:
            bases.append(os.path.realpath(home))
        if index + 1 < len(words) and not words[index + 1].startswith("-"):
            bases.append(_absolute(words[index + 1], cwd, home))
    return list(dict.fromkeys(bases))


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


def names_protected(command: str, cwd: str, config: GuardConfig) -> bool:
    """Whether a shell command line names a protected path or a self-protection marker.

    Defence in depth: the line is read through ``~``, ``~user``, ``$HOME``, brace expansion,
    quote-splitting, ``..`` from the working directory, globs, ``$PWD``, and bare names taken from
    the working directory or from a directory the line ``cd``s to (or ``-C``/``--chdir``s to).
    A line with an expansion it cannot evaluate where a path is written, or a
    ``/proc/<pid>/cwd``, is denied (:func:`_unevaluable_in_a_path`). What a script it runs will do
    is not known.
    """
    if UNREADABLE_QUOTING.search(command) or UNPARSED_EXPANSION.search(command):
        return True
    if _unevaluable_in_a_path(command):
        return True
    flat = _flat(command, config.home, cwd)
    if any(marker in flat for marker in SELF_PROTECTION_MARKERS):
        return True
    roots = [r for r in config.protected if r]
    for root in roots:
        if root in flat or os.path.realpath(root) in flat:
            return True
    words = _words(flat)
    if words is None:
        return True  # more alternatives than can be judged
    real_roots = _real(roots)
    bases = _bases(words, cwd, config.home)
    # $PWD is the working directory, or the directory of a ``cd``: read once for each.
    words = [
        w.replace("${PWD}", base).replace("$PWD", base) if "$PWD" in w or "${PWD}" in w else w
        for w in words
        for base in (bases if "$PWD" in w or "${PWD}" in w else [""])
    ]
    if any(_names_under(word, base, real_roots, config.home) for word in words for base in bases):
        return True
    return _links_to_an_ancestor(flat, bases, real_roots, config.home)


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
