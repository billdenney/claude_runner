"""The supervisor's own user, and whether an account's ``linux_user`` can be reached.

An account with a ``linux_user`` other than the supervisor's own runs its
workers through ``sudo -n -u <linux_user>``. :func:`sudo_problem` is the
check :func:`config.loader.resolve_accounts` applies to every account, so
an account whose ``linux_user`` cannot be reached takes no tasks, as one
whose ``runner-account.toml`` does not load; the dispatcher checks again
when it builds the worker's command line.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)


def current_username() -> str:
    """The supervisor's own Linux username; empty when it cannot be looked up.

    A failed lookup (an unmapped uid in a container) is logged at DEBUG, and
    then every ``linux_user`` counts as another user's.
    """
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except Exception as exc:
        logger.debug("could not resolve current username: %s", exc)
        return ""


def needs_sudo(linux_user: str | None) -> bool:
    """Whether a worker for ``linux_user`` runs through ``sudo``."""
    return bool(linux_user) and linux_user != current_username()


class SudoUnavailable(RuntimeError):
    """``sudo`` is not on ``PATH``, so a command cannot be run as another user."""


ENV_PAIR_NAMES = frozenset(
    {
        "HOME",
        "TASK_ID",
        "CLAUDE_CONFIG_DIR",
        "TMPDIR",
        "TMP",
        "TEMP",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
    }
)
"""The only names that travel as ``NAME=value`` arguments of the ``env`` wrapper. They are on the
command line, where ``/proc/<pid>/cmdline`` shows them to every local user for as long as
``sudo`` runs, so what they hold is a path or an id and never a secret. ``TMPDIR``, ``TMP`` and
``TEMP`` carry the worker's per-task on-disk temp directory so workers run as another user never
exhaust a small ``/tmp`` tmpfs. The three ``GIT_CONFIG_*`` names carry one setting --
``core.hooksPath``, pointed at the account's read-only hook root, so every commit an ``agy``
worker makes carries a ``Co-Authored-By`` naming the model
(:meth:`backends.agy.AgyBackend.worker_git_env`). Only index 0 is listed, because one setting is
all a backend has needed: a second would be ``GIT_CONFIG_KEY_1`` and belongs here too, with its
reason. A name is judged exactly: one that merely looks harmless
(``MAX_TOKENS``) is refused like one that looks secret, because the builder cannot tell from a
name what a value is. A backend that needs another one adds it here, with the reason."""

SECRET_NAMES = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CTR_PROBE_TOKEN"})
"""The only names a secret is handed over under (``secrets=``). The user's own ``sh`` exports
each one before it ``exec``s the command, so a name that ``sh`` or the dynamic loader reads
(``PATH``, ``IFS``, ``ENV``, ``BASH_ENV``, ``LD_PRELOAD``, ``BASH_FUNC_*``, ...) would change what
runs as that user: nothing outside this set is exported. ``CTR_PROBE_TOKEN`` is the doctor's
check that the hand-off works."""


@dataclass(frozen=True)
class SudoCommand:
    """A command run as another user: its command line, and what goes on its standard input."""

    argv: list[str]
    stdin: str | None = None
    """The secrets, one per line, in the order they are read; ``None`` when there are none.
    The caller opens a pipe, writes this, and closes it."""


def sudo_command(
    linux_user: str,
    argv: Sequence[str],
    *,
    home: str | None = None,
    env: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
) -> SudoCommand:
    """``argv`` run as ``linux_user``: the one place a ``sudo`` command line is built.

    ``sudo -n -u <user> env HOME=<home> NAME=value... <argv>``: ``-n`` fails instead of asking
    for a password, and the ``env`` wrapper is the whole environment the command gets, so the
    supervisor's own (tokens, keys) does not cross. With no ``home`` and no ``env`` the command
    is ``sudo -n -u <user> <argv>``, for a question that does not read ``HOME`` (a ``test``, a
    ``find``) and so needs no user lookup. Raises :class:`SudoUnavailable` when ``sudo`` is not
    on ``PATH``; there is no fallback to a bare ``sudo``.

    ``env`` holds what is safe to show: it is on the command line. A name outside
    :data:`ENV_PAIR_NAMES` there is a :class:`ValueError` saying a secret goes through
    ``secrets``. A secret is passed in ``secrets``, under one of :data:`SECRET_NAMES`, and
    travels on the command's standard input: the user's own ``sh`` reads one line
    per name, exports it, and ``exec``s the command, so it is in neither ``sudo``'s arguments nor
    its environment, only in the environment of the command, which is the user's. The caller writes
    :attr:`SudoCommand.stdin` to the pipe. This needs ``sudo`` to let the supervisor run ``sh``
    as the user, which the supervisor needs anyway (the doctor's ``account_sudo`` asks).
    """
    sudo = shutil.which("sudo")
    if sudo is None:
        raise SudoUnavailable(f"linux_user={linux_user!r} requested but sudo not on PATH")
    pairs = dict(env or {})
    for name in pairs:
        if name not in ENV_PAIR_NAMES:
            raise ValueError(
                f"{name} may not be given on the command line (only {sorted(ENV_PAIR_NAMES)} "
                "travel there, and the value of one is shown to every local user); "
                "a secret goes through `secrets=`"
            )
    if home is not None:
        pairs = {"HOME": home, **pairs}
    prefix = [sudo, "-n", "-u", linux_user]
    if pairs:
        prefix += ["env", *(f"{k}={v}" for k, v in pairs.items())]
    if not secrets:
        return SudoCommand([*prefix, *argv])
    for name, value in secrets.items():
        if name not in SECRET_NAMES:
            raise ValueError(
                f"{name!r} may not be handed over as a secret (only {sorted(SECRET_NAMES)}: "
                "the user's shell exports the name before it runs the command)"
            )
        if "\n" in value or "\0" in value:
            raise ValueError(f"the value of {name} holds a line break or a NUL")
    reads = " && ".join(f"IFS= read -r {n} && export {n}" for n in secrets)
    script = f'{reads} && exec "$@"'
    return SudoCommand(
        [*prefix, "sh", "-c", script, "sh", *argv],
        "".join(f"{value}\n" for value in secrets.values()),
    )


def capture_refusal(linux_user: str | None) -> str | None:
    """Why the TTY usage capture cannot read the usage of an account run as ``linux_user``.

    The capture starts ``claude`` as the supervisor, with the supervisor's own login. For an
    account that runs as another user it would report the supervisor's usage under that
    account's name (an empty ``config_dir``), or prepare and read the other user's
    directory as the supervisor (a set one). Running it through ``sudo`` is not supported;
    the API source reads that user's own token. ``None`` for the supervisor's own user.
    """
    if not needs_sudo(linux_user):
        return None
    return (
        f"the TTY usage capture runs claude as the supervisor, not as {linux_user!r}, so it "
        f"would report the supervisor's own usage for this account, or write {linux_user!r}'s "
        'directory as the supervisor; set [usage].source = "api", which reads that user\'s '
        "own token"
    )


def sudo_problem(linux_user: str | None) -> str | None:
    """Why a worker for ``linux_user`` cannot be started, or ``None``.

    It needs ``sudo`` and ``sudo`` is not on PATH. Whether ``sudo -n``
    then admits the supervisor's user is the doctor's ``account_sudo``
    check, since probing it runs a command.
    """
    if needs_sudo(linux_user) and shutil.which("sudo") is None:
        return f"linux_user={linux_user!r} requested but sudo not on PATH"
    return None
