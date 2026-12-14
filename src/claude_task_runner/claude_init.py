"""Pre-initialize a ``CLAUDE_CONFIG_DIR`` so spawned ``claude`` subprocesses
don't get stuck at first-run onboarding or per-directory trust prompts.

The interactive ``claude`` TUI (which the runner uses for ``/usage`` captures)
gates on these keys in ``<config_dir>/.claude.json``:

* ``hasCompletedOnboarding`` — when missing/False, claude shows the
  first-run theme picker before drawing the TUI's input field. The
  picker's contiguous-ASCII markers are split by ``\\x1b[1C`` cursor
  escapes, which makes it hard to dismiss reliably from pexpect.
* ``projects[<abs_dir>].hasTrustDialogAccepted`` — when missing/False
  for the spawn's CWD, claude shows the per-directory "Quick safety
  check" prompt. Same ANSI-split problem when trying to dismiss.
* ``fullscreenUpsellSeenCount`` — below :data:`FULLSCREEN_UPSELL_LIMIT`,
  Claude Code 2.1.318 may open a "Try the new fullscreen renderer?"
  dialog over the input box, with "Yes, try it" focused, so a stray Enter
  would opt in.

This module's :func:`ensure_initialized` sets all three ahead of time.
It is idempotent (re-running it is a fast no-op once the flags are set)
and atomic (tmp + ``os.replace``), so calling it on every spawn is cheap.

See ADR notes adjacent to ``usage/capture.py`` for background.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from claude_task_runner import path_stat
from claude_task_runner.as_user import AsUserError, Runner, run_as_user
from claude_task_runner.config.linux_user import needs_sudo
from claude_task_runner.config.paths import effective_config_dir, expand_task_path

logger = logging.getLogger(__name__)

_ABSENT = 3
"""The status the read script exits with when ``.claude.json`` is not there."""

_READ_SCRIPT = 'if test -f "$1"; then cat -- "$1"; else exit 3; fi'
_WRITE_SCRIPT = (
    'set -e; umask 077; trap \'rm -f -- "$1.tmp"\' EXIT; cat > "$1.tmp"; mv -f -- "$1.tmp" "$1"'
)
"""What the other user's shell runs: the new content comes on stdin and replaces the file
whole (mode 0600, the user's own), so a reader sees the old file or the new one."""


class ClaudeInitError(RuntimeError):
    """The state of an account that runs as another user could not be prepared. Raised, not
    logged: the worker would stop at the trust dialog of a directory nobody can answer."""


FULLSCREEN_UPSELL_LIMIT = 3
"""The ``fullscreenUpsellSeenCount`` at which Claude Code stops offering the
fullscreen renderer: ``M3t`` in the 2.1.318 bundle, which shows the offer
only while the count is below it and counts each showing."""


def _set_flags(data: dict[str, Any], trust_key: str) -> bool:
    """Set the three flags in ``data`` and say whether any changed; ``False`` as well for a
    ``projects`` or an entry of another shape, which is left alone."""
    changed = False
    if data.get("hasCompletedOnboarding") is not True:
        data["hasCompletedOnboarding"] = True
        changed = True

    seen = data.get("fullscreenUpsellSeenCount")
    if isinstance(seen, bool) or not isinstance(seen, int) or seen < FULLSCREEN_UPSELL_LIMIT:
        data["fullscreenUpsellSeenCount"] = FULLSCREEN_UPSELL_LIMIT
        changed = True

    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        return False
    entry = projects.setdefault(trust_key, {})
    if not isinstance(entry, dict):
        return False
    if entry.get("hasTrustDialogAccepted") is not True:
        entry["hasTrustDialogAccepted"] = True
        changed = True
    return changed


def _ensure_initialized_as_user(
    linux_user: str, config_file: Path, trust_dir: str | Path, run: Runner | None
) -> bool:
    """:func:`ensure_initialized` for the file of another user, read and replaced as that user.

    A file that is not there is left for ``claude`` to make. One that is there and cannot be
    read or replaced is a :class:`ClaudeInitError`: written by the supervisor it would be a
    file the user cannot read, and not written the worker would block on the trust dialog.
    """
    trust_key = str(expand_task_path(trust_dir, "working_dir").resolve())
    try:
        read = run_as_user(
            linux_user, ["sh", "-c", _READ_SCRIPT, "sh", str(config_file)], set_home=True, run=run
        )
        if read.returncode == _ABSENT:
            return False
        if read.returncode != 0:
            raise ClaudeInitError(
                f"cannot read {config_file} as {linux_user!r} (exit {read.returncode}): "
                f"{(read.stderr or '').strip() or 'no message'}"
            )
        try:
            data = json.loads(read.stdout)
        except ValueError as exc:
            logger.debug("ensure_initialized: cannot parse %s: %s", config_file, exc)
            return False
        if not isinstance(data, dict) or not _set_flags(data, trust_key):
            return False
        written = run_as_user(
            linux_user,
            ["sh", "-c", _WRITE_SCRIPT, "sh", str(config_file)],
            set_home=True,
            input=json.dumps(data, indent=2, ensure_ascii=False),
            run=run,
        )
    except AsUserError as exc:
        raise ClaudeInitError(f"cannot prepare {config_file} as {linux_user!r}: {exc}") from exc
    if written.returncode != 0:
        raise ClaudeInitError(
            f"cannot write {config_file} as {linux_user!r} (exit {written.returncode}): "
            f"{(written.stderr or '').strip() or 'no message'}"
        )
    return True


def ensure_initialized(
    config_dir: str | Path | None,
    trust_dir: str | Path,
    linux_user: str | None = None,
    run: Runner | None = None,
) -> bool:
    """Ensure ``config_dir/.claude.json`` is past onboarding and trusts ``trust_dir``.

    It also sets ``fullscreenUpsellSeenCount`` to
    :data:`FULLSCREEN_UPSELL_LIMIT`, so the fullscreen-renderer offer stays
    closed. Only an integer count at or above the limit is left as it is;
    anything else (a lower count, a float such as ``5.0``, a string such as
    ``"5"``, a bool, a missing key) becomes the limit.

    Parameters
    ----------
    config_dir
        ``CLAUDE_CONFIG_DIR`` to prepare. Empty / ``None`` means the
        default ``~/.claude``.
    trust_dir
        Directory that the spawned ``claude`` will run in. Resolved to
        an absolute canonical path before being used as the
        ``projects`` dict key.
    linux_user
        The user the worker runs as. Another user's ``.claude.json`` is theirs, so it is
        read and replaced as that user through ``sudo``; this raises
        :class:`ClaudeInitError` when that cannot be done, where the supervisor's own
        file is prepared on a best-effort basis.

    Returns
    -------
    bool
        ``True`` if the file was rewritten, ``False`` if no change was
        needed or the file/dir is not in a state we can safely touch
        (missing config, malformed JSON, unexpected schema).

    Notes
    -----
    No-op when ``.claude.json`` does not yet exist — ``claude`` itself
    creates it on first launch, and a subsequent call will flip the
    flags then.
    """
    # Both callers, the dispatcher and the usage capture, have expanded
    # config_dir already and turned a failure into their own error.
    cfg_path = effective_config_dir(config_dir, linux_user)
    config_file = cfg_path / ".claude.json"
    if needs_sudo(linux_user):
        return _ensure_initialized_as_user(str(linux_user), config_file, trust_dir, run)
    try:
        if not path_stat.is_file(config_file):
            return False
    except OSError as exc:
        # A parent that denies access.
        logger.debug("ensure_initialized: cannot check %s: %s", config_file, exc)
        return False

    # Raises TaskPathError for a working_dir whose ~user names no user; the
    # dispatcher parks the task (cannot start the worker).
    trust_key = str(expand_task_path(trust_dir, "working_dir").resolve())

    try:
        data = json.loads(config_file.read_text())
    except (OSError, ValueError) as exc:
        # ValueError: JSONDecodeError, bytes the default encoding cannot
        # decode, and the bare one json raises for an integer past the
        # interpreter's digit limit.
        logger.debug("ensure_initialized: cannot parse %s: %s", config_file, exc)
        return False
    if not isinstance(data, dict):
        return False

    changed = _set_flags(data, trust_key)
    if not changed:
        return False

    # Atomic write: rename onto the target preserves either old or new
    # for any concurrent reader. The 0o600 chmod mirrors what claude
    # writes (the existing file is mode 600 in observed installations).
    # ADR-0019: this write can race with concurrent writes by ``claude``
    # itself; we accept last-writer-wins (the onboarding/trust flags are
    # sticky, so a lost race self-heals on the next spawn). See
    # docs/decisions/0019-pre-init-claude-config-before-spawn.md.
    tmp = config_file.with_name(config_file.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, config_file)
    except OSError as exc:
        logger.debug("ensure_initialized: write to %s failed: %s", config_file, exc)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False
    return True
