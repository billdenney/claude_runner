"""The error a task YAML nested 1,000 or more flow levels deep gets, by
YAML loader.

``queue.store`` stops composing past :data:`MAX_YAML_DEPTH` levels and
reports the list that holds the too-deep node. LibYAML 0.2.6 (bundled with
PyYAML 6.0.4) also stops at :data:`LIBYAML_MAX_NESTING` levels, and its
scanner reads a flow collection ahead of the composer, so on flow nesting
that deep its "exceeded maximum nesting depth" comes first. Block nesting
is not read ahead and still gets the composer's error. LibYAML 0.2.5
(bundled with PyYAML 6.0.3) and the pure-Python loader have no limit of
their own. Tests compare against :func:`deep_nesting_error` instead of
either message.
"""

from __future__ import annotations

from pathlib import Path

from claude_task_runner.queue.store import MAX_YAML_DEPTH

LIBYAML_MAX_NESTING = 1000
"""LibYAML's own nesting limit, from 0.2.6 on."""


def libyaml_limits_nesting(backend: str) -> bool:
    """Whether the loader ``backend`` (a ``yaml_backend`` value) names
    stops at :data:`LIBYAML_MAX_NESTING` levels by itself."""
    if backend != "libyaml":
        return False
    # Imported here: a PyYAML built without LibYAML has no yaml._yaml.
    from yaml import _yaml

    return bool(_yaml.get_version() >= (0, 2, 6))


def deep_nesting_error(path: Path, backend: str) -> str:
    """The ``QueueSchemaError`` message ``load_task(path)`` raises under
    ``backend``, for a task whose line 4 is ``tags: `` followed by at least
    :data:`LIBYAML_MAX_NESTING` ``[``.

    The composer's error points at the level-64 list, the 63rd ``[``
    (0-based column 6 + 62, printed 1-based); LibYAML's points at the
    1,000th ``[``.
    """
    if libyaml_limits_nesting(backend):
        return (
            f"{path}: invalid YAML: while increasing flow level\n"
            "exceeded maximum nesting depth\n"
            f'  in "{path}", line 4, column {6 + LIBYAML_MAX_NESTING}'
        )
    return (
        f"{path}: invalid YAML: while composing a collection\n"
        f'  in "{path}", line 4, column {6 + MAX_YAML_DEPTH - 1}\n'
        f"found a node nested more than {MAX_YAML_DEPTH} levels deep (MAX_YAML_DEPTH)"
    )
