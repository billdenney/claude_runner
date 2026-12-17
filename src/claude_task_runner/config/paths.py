"""Expanding a leading ``~`` in a configured path, with a typed error.

``Path.expanduser`` raises :class:`RuntimeError` when a leading ``~user``
names no user, and opening a path with a NUL byte raises
:class:`ValueError`. Neither belongs in code that must keep running, such
as the supervisor's tick loop or a dispatch thread. So this module is the
one place that calls ``expanduser`` (``tests/unit/test_expanduser_gate.py``
enforces that), and it raises a :class:`PathExpansionError` subclass
instead, which each caller turns into its own error:

* :func:`expand_config_dir` for an account's ``config_dir``
  (:class:`ConfigDirError`). The queue TOML refuses one that cannot be
  expanded when it loads; later it fails only that account.
* :func:`effective_config_dir` for the directory a worker of an account
  really uses, the one place that says what an empty ``config_dir`` means.
* :func:`expand_task_path` for a task's ``working_dir`` or
  ``additional_dirs`` entry, or ``[worktree_reclaim].lock_file``
  (:class:`TaskPathError`). A dispatch parks only that task, ``--add-dir``
  skips the entry, a reclaim pass skips the task, and the lock file is
  refused when the queue TOML loads.
"""

from __future__ import annotations

from pathlib import Path

from claude_task_runner.config.linux_user import needs_sudo

DEFAULT_CONFIG_DIR = "~/.claude"
"""Where ``claude`` keeps its state when ``CLAUDE_CONFIG_DIR`` is not set."""


class PathExpansionError(ValueError):
    """A path whose leading ``~user`` names no user, or that holds a NUL byte."""


class ConfigDirError(PathExpansionError):
    """An account's ``config_dir`` that cannot be expanded."""


class TaskPathError(PathExpansionError):
    """A task path, or another path from the queue's settings, that cannot be expanded."""


def _expand(path: str | Path, what: str, error: type[PathExpansionError]) -> Path:
    text = str(path)
    if "\0" in text:
        raise error(f"{what} {text!r} contains a NUL byte")
    try:
        return Path(text).expanduser()
    except RuntimeError as exc:
        raise error(f"{what} {text!r} cannot be expanded: {exc}") from exc


def expand_config_dir(config_dir: str) -> Path:
    """``config_dir`` with a leading ``~`` or ``~user`` expanded.

    Raises :class:`ConfigDirError`, naming ``config_dir``, when it cannot
    be expanded or holds a NUL byte.
    """
    return _expand(config_dir, "config_dir", ConfigDirError)


def existing_config_dir(config_dir: str) -> Path:
    """:func:`expand_config_dir`, checked to exist, for a worker's or a
    capture's ``CLAUDE_CONFIG_DIR``.

    Raises :class:`ConfigDirError` when it cannot be expanded, does not
    exist, or cannot be checked: ``Path.exists`` raises, rather than
    returning ``False``, for a parent that denies access.
    """
    path = expand_config_dir(config_dir)
    try:
        path.stat()
    except FileNotFoundError:
        raise ConfigDirError(f"CLAUDE_CONFIG_DIR does not exist: {path}") from None
    except OSError as exc:
        raise ConfigDirError(f"cannot check CLAUDE_CONFIG_DIR {path}: {exc}") from exc
    return path


def user_home(linux_user: str) -> Path:
    """The home directory of the Linux user ``linux_user``.

    Raises :class:`ConfigDirError` when ``linux_user`` is not a plain user name or the
    host has no such user. This is the home dispatch gives a worker that runs as that
    user (it pins ``HOME`` to it), and where that user's ``claude`` keeps its state.
    """
    if not linux_user or "/" in linux_user:
        raise ConfigDirError(f"linux_user {linux_user!r} is not a user name")
    return expand_config_dir(f"~{linux_user}")


def effective_config_dir(config_dir: str | Path | None, linux_user: str | None = None) -> Path:
    """The directory a worker of an account keeps its state in.

    The one place that says what an empty ``config_dir`` means. A set
    ``config_dir`` is expanded as dispatch expands it, with the supervisor's
    ``~``: dispatch exports it as ``CLAUDE_CONFIG_DIR`` and the worker uses it
    as given. An empty one is ``claude``'s default, ``~/.claude`` of the user
    the worker runs as. That is the supervisor's, unless ``linux_user`` is
    another user: dispatch then runs the worker through ``sudo -n -u
    <linux_user> env HOME=<that user's home>`` and exports no
    ``CLAUDE_CONFIG_DIR``, so it is ``~<linux_user>/.claude``. Every reader of an
    account's state asks this function with the account's ``linux_user``. The
    usage capture is the exception: it runs ``claude`` as the supervisor, so it
    asks without one and reads the supervisor's own.

    Raises :class:`ConfigDirError` when it cannot be expanded, or when
    ``linux_user`` names no user. The directory is not checked to exist: an
    account that has run nothing has none.
    """
    text = "" if config_dir is None else str(config_dir)
    if text:
        return expand_config_dir(text)
    if linux_user and needs_sudo(linux_user):
        return user_home(linux_user) / ".claude"
    return expand_config_dir(DEFAULT_CONFIG_DIR)


class TaskTemplateError(ValueError):
    """A per-task path template could not be rendered: it names a placeholder other
    than ``{task_id}`` (a typo such as ``{taskid}``) or is not a format string. Raised
    where the template is used, not when the settings load."""


def render_task_template(template: str, task_id: str, setting: str) -> Path | None:
    """``template`` with ``{task_id}`` substituted, as a :class:`Path`; ``None`` for an
    empty or blank template (none configured). ``setting`` names the template's key
    in the :class:`TaskTemplateError` an unknown placeholder or a bad format raises."""
    stripped = template.strip()
    if not stripped:
        return None
    try:
        rendered = stripped.format(task_id=task_id)
    except KeyError as exc:
        raise TaskTemplateError(
            f"{setting}={template!r} references unknown placeholder {exc.args[0]!r}; "
            "only {task_id} is supported"
        ) from exc
    except (IndexError, ValueError) as exc:
        raise TaskTemplateError(
            f"{setting}={template!r} is not a valid format string: {exc}"
        ) from exc
    return Path(rendered)


def expand_task_path(path: str | Path, what: str) -> Path:
    """``path`` with a leading ``~`` or ``~user`` expanded.

    ``what`` names the path in the error, e.g. ``"working_dir"``. Raises
    :class:`TaskPathError` when it cannot be expanded or holds a NUL byte.
    """
    return _expand(path, what, TaskPathError)
