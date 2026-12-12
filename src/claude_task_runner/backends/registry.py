"""Finding and loading backends (ADR-0045).

A backend is a class that implements :class:`~claude_task_runner.backends.base.Backend`
and is registered in the ``claude_task_runner.backends`` entry-point group. The
built-ins are registered there by this package's own ``pyproject.toml``, the way a
third-party package registers its own, so a new service is one package with one
entry and no core edit::

    [project.entry-points."claude_task_runner.backends"]
    myservice = "my_package.backend:MyBackend"

Two properties keep this safe to deploy:

* **A stale install keeps working.** An editable install records its entry points
  when it is installed, so a supervisor restarted on newer code without a reinstall
  would find no ``claude`` backend. :data:`BUILTIN_SPECS` lists the built-ins' specs
  too, and names the metadata lacks are taken from it. A test fails if the two
  differ, and the doctor warns (:func:`stale_builtins`).
* **A bad plugin fails alone.** A backend is imported when an account names it or
  the doctor lists backends. One that cannot be imported, does not implement the
  interface, or declares another ``api_version`` raises :class:`BackendLoadError`
  naming the distribution; accounts on other backends are unaffected. A name that
  two distributions register to different classes is unusable the same way, and
  only a queue that names it fails.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import metadata
from typing import Any

from claude_task_runner.backends.base import Backend, check_backend

GROUP = "claude_task_runner.backends"
"""The entry-point group a backend registers in."""

BUILTIN_SPECS: dict[str, str] = {
    "claude": "claude_task_runner.backends.claude:ClaudeBackend",
    "agy": "claude_task_runner.backends.agy:AgyBackend",
}
"""The built-in backends, as they are registered in ``pyproject.toml``."""


class BackendLoadError(RuntimeError):
    """A backend could not be found or loaded; the message names where it came from."""


@dataclass(frozen=True)
class BackendSpec:
    """Where a backend comes from: its name, ``module:attribute`` and distribution."""

    name: str
    value: str
    distribution: str
    """The distribution that registered it, or ``"<built-in table>"`` for a
    built-in the installed metadata lacks."""


_loaded: dict[str, Backend] = {}


def _scan() -> tuple[dict[str, BackendSpec], dict[str, str]]:
    """The registered backends and the names that cannot be resolved, with why.

    Two distributions registering one name to different classes is a clash: the
    name is unusable, and only a configuration that names it fails
    (:func:`load_backend`, the settings validator). Every other backend, and a
    queue that does not use the clashing one, are unaffected.
    """
    found: dict[str, BackendSpec] = {}
    clashes: dict[str, str] = {}
    for entry in metadata.entry_points(group=GROUP):
        dist = entry.dist.name if entry.dist is not None else "<unknown distribution>"
        spec = BackendSpec(name=entry.name, value=entry.value, distribution=dist)
        earlier = found.get(entry.name)
        if earlier is not None and earlier.value != spec.value:
            clashes[entry.name] = (
                f"backend {entry.name!r} is registered twice: {earlier.value} by "
                f"{earlier.distribution} and {spec.value} by {spec.distribution}"
            )
        found[entry.name] = spec
    for name, value in BUILTIN_SPECS.items():
        # A built-in's name is the package's own: another distribution registering it to
        # another class is a clash with the table, not a replacement for the built-in.
        other = found.get(name)
        if name not in clashes and other is not None and other.value != value:
            clashes[name] = (
                f"backend {name!r} is registered twice: {value} by <built-in table> and "
                f"{other.value} by {other.distribution}"
            )
    for name in clashes:
        found.pop(name, None)
    for name, value in BUILTIN_SPECS.items():
        if name not in clashes:
            found.setdefault(
                name, BackendSpec(name=name, value=value, distribution="<built-in table>")
            )
    return found, clashes


def clashes() -> dict[str, str]:
    """The names more than one distribution registers to different classes, each with
    a message naming both."""
    return _scan()[1]


def stale_builtins() -> list[str]:
    """The built-in backends the installed entry-point metadata does not list.

    Non-empty means the package was updated without being reinstalled; the
    backends still load, from :data:`BUILTIN_SPECS`.
    """
    registered = {entry.name for entry in metadata.entry_points(group=GROUP)}
    return sorted(name for name in BUILTIN_SPECS if name not in registered)


def backend_enabled(table: Mapping[str, Mapping[str, Any]], name: str) -> bool:
    """Whether the backend ``name`` may be used, given the ``[backends]`` tables.

    ``claude`` always may. Any other backend must be switched on with
    ``enabled = true`` in its ``[backends.<name>]`` table: that is the operator's
    explicit statement that this queue may use it, and some backends send their
    input to a third party.
    """
    return name == "claude" or table.get(name, {}).get("enabled") is True


def backend_names() -> list[str]:
    """The names of the registered backends, sorted. A name that clashes is listed:
    it is registered, and :func:`load_backend` says what is wrong with it."""
    found, clashing = _scan()
    return sorted({*found, *clashing})


def load_backend(name: str) -> Backend:
    """The backend registered as ``name``, loaded once.

    Raises :class:`BackendLoadError` for a name nothing registers (listing those
    that are registered), a name two distributions register to different classes,
    a spec that does not import, and a class that does not implement the interface.
    """
    cached = _loaded.get(name)
    if cached is not None:
        return cached
    registered, clashing = _scan()
    if name in clashing:
        raise BackendLoadError(clashing[name])
    spec = registered.get(name)
    if spec is None:
        raise BackendLoadError(
            f"no backend named {name!r} is registered; the backends are: "
            f"{', '.join(sorted({*registered, *clashing}))}"
        )
    where = f"{spec.value} ({spec.distribution})"
    module_name, _, attribute = spec.value.partition(":")
    try:
        cls: Any = importlib.import_module(module_name)
        for part in attribute.split("."):  # ``module:Class`` or ``module:Outer.Inner``
            cls = getattr(cls, part)
        instance = cls()
    except Exception as exc:
        raise BackendLoadError(f"backend {name!r} from {where} did not load: {exc!r}") from exc
    try:
        backend = check_backend(instance, source=where)
    except TypeError as exc:
        raise BackendLoadError(str(exc)) from exc
    if backend.name != name:
        raise BackendLoadError(
            f"backend registered as {name!r} from {where} calls itself {backend.name!r}"
        )
    _loaded[name] = backend
    return backend
