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
from collections.abc import Sequence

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


def sudo_argv(linux_user: str, argv: Sequence[str], *, home: str | None = None) -> list[str]:
    """``argv`` run as ``linux_user``: the one place a ``sudo`` command line is built.

    ``sudo -n -u <user> env HOME=<home> <argv>``: ``-n`` fails instead of asking for a
    password, and the ``env`` wrapper is the whole environment the command gets, so the
    supervisor's own (tokens, keys) does not cross. With no ``home`` the command is
    ``sudo -n -u <user> <argv>``, for a question that does not read ``HOME`` (a ``test``, a
    ``find``) and so needs no user lookup. Raises :class:`SudoUnavailable` when ``sudo`` is
    not on ``PATH``; there is no fallback to a bare ``sudo``.
    """
    sudo = shutil.which("sudo")
    if sudo is None:
        raise SudoUnavailable(f"linux_user={linux_user!r} requested but sudo not on PATH")
    prefix = [sudo, "-n", "-u", linux_user]
    if home is not None:
        prefix += ["env", f"HOME={home}"]
    return [*prefix, *argv]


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
