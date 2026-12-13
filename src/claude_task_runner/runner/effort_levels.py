"""TOML-driven effort-level validation per model.

See ADR-0010. Effort levels accepted by Claude Code vary by model and
change as Anthropic adds or removes them. We never hardcode them as a
``Literal`` — they live in ``[effort_levels]`` of the merged settings.

Public surface:

* :func:`validate_effort` — raise :class:`UnknownEffortLevel` if the
  given ``(model, effort)`` is not in the configured set, including a
  model with no configured set at all.
* :func:`hold_reason` / :func:`is_hold_reason` — the ``deferred_reason``
  the supervisor writes when it parks a task whose pair fails
  :func:`validate_effort`, and the test for one it wrote.
* :data:`RETIRED_EFFORT_LEVELS` — old spellings still read from files,
  each mapped to the name the ``claude`` CLI accepts.

The task schema cannot run :func:`validate_effort`, because the accepted
sets come from the merged settings, which ``queue.store.load_task`` never
sees. So each place that has the settings in hand checks the pair itself:
``queue add`` before it writes a task, the supervisor's candidate
selector before it dispatches one (parking a mismatched task as
``deferred``, see :func:`hold_reason`), both force-dispatch paths, the
doctor's ``task_yamls`` check and ``queue list``. The dispatcher then
passes the effort to ``claude`` as ``--effort <level>``, and the doctor's
``effort_levels_cli`` check confirms the installed CLI accepts every
configured level.
"""

from __future__ import annotations

RETIRED_EFFORT_LEVELS: dict[str, str] = {
    "extra_high": "xhigh",
}
"""Old effort spellings the runner still reads, each mapped to the name the
``claude`` CLI accepts.

``claude --effort`` takes ``low``, ``medium``, ``high``, ``xhigh`` and ``max``
(Claude Code 2.1.281). It does not fail on a name it does not know: it
warns on stderr and runs at the model's default effort, so a task would
quietly lose the effort it asked for. Until 2026-09-26 the runner spelled
``xhigh`` as ``extra_high``, so queue TOMLs and task YAMLs written before
then may still say that. ``config.loader.load_settings`` and
``queue.store.load_task`` read each old spelling as its new name and warn
once per file, so those files keep working unedited. New input is not
renamed: ``queue add --effort extra_high`` is refused with a pointer to the
new name (see :class:`UnknownEffortLevel`)."""


class UnknownEffortLevel(ValueError):
    """The given effort is not configured for the given model.

    Carries both ``model`` and ``effort`` so callers can build a useful
    error message including the accepted set.
    """

    def __init__(self, model: str, effort: str, accepted: list[str] | None) -> None:
        self.model = model
        self.effort = effort
        self.accepted = accepted
        if accepted is None:
            super().__init__(
                f"model {model!r} has no effort levels configured; "
                f'add "{model}" = [<levels>] under [effort_levels] in '
                "claude_runner.toml or use a configured model"
            )
        else:
            message = (
                f"effort {effort!r} not in accepted set for model {model!r}: {sorted(accepted)}"
            )
            renamed = RETIRED_EFFORT_LEVELS.get(effort)
            if renamed is not None:
                message += f"; {effort!r} is now {renamed!r}, the claude CLI's name for it"
            super().__init__(message)


def validate_effort(
    model: str,
    effort: str,
    effort_levels: dict[str, list[str]],
) -> None:
    """Raise :class:`UnknownEffortLevel` if the (model, effort) pair is
    not configured.

    A missing model entry is treated as "no effort levels configured" —
    the error message guides the operator to add a ``[effort_levels]``
    entry.
    """
    if model not in effort_levels:
        raise UnknownEffortLevel(model, effort, accepted=None)
    accepted = effort_levels[model]
    if effort not in accepted:
        raise UnknownEffortLevel(model, effort, accepted=accepted)


HOLD_REASON_PREFIX = "invalid effort: "
"""Prefix of the ``deferred_reason`` the supervisor writes when it parks a
task whose ``(model, effort)`` pair fails :func:`validate_effort`.

The supervisor un-parks only a task whose reason carries this prefix, so a
pre-dispatch hook's deferral, a readiness hold and an operator's manual
park are never cleared by the effort check."""


def hold_reason(exc: UnknownEffortLevel) -> str:
    """Format ``exc`` into the ``deferred_reason`` the supervisor writes."""
    return HOLD_REASON_PREFIX + str(exc)


NO_BACKEND_HOLD_PREFIX = "no backend can serve this task: "
"""Prefix of the ``deferred_reason`` written when the account's backend refuses a
task for a reason other than its (model, effort) pair: a capability the task needs
that the backend cannot give, a task field it has no meaning for, a backend that
cannot be used (ADR-0045). The selector checks the task against every account
(:func:`backends.routing.hold_reason`) and un-parks it, with the effort hold, only
once some account may take it, so fixing the configuration releases the task and
nothing else does."""


def is_hold_reason(reason: str | None) -> bool:
    """True iff ``reason`` is a ``deferred_reason`` :func:`hold_reason` wrote, or
    one that parks a task its backend refused (:data:`NO_BACKEND_HOLD_PREFIX`)."""
    return reason is not None and reason.startswith((HOLD_REASON_PREFIX, NO_BACKEND_HOLD_PREFIX))
