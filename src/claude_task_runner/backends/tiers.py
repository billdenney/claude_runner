"""What a task asks for, and who may see it.

A task asks for one model, or for a tier whose rows each name a (backend, model,
effort) that may serve it, in the operator's order of preference (ADR-0046). Its data
rules say which providers may receive its prompt (ADR-0047 section 4). Both are read
here against the merged settings; :mod:`claude_task_runner.backends.routing` asks
each account's backend whether it serves one of the asks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from claude_task_runner.backends.base import Refusal, RefusalCode
from claude_task_runner.queue.schema import DEFAULT_MODEL

if TYPE_CHECKING:
    from claude_task_runner.config.schema import Settings
    from claude_task_runner.queue.schema import Task

DEFAULT_PROVIDERS = frozenset({"anthropic"})
"""The providers a task's prompt may go to when neither the task nor
``[queue].default_data_rule`` names a data rule: where every task went before other
backends existed."""


@dataclass(frozen=True)
class Ask:
    """One (model, effort) a task may be served with."""

    model: str
    """The model id the backend is asked for."""
    effort: str
    """The effort the backend is asked for: the task's, mapped by the row's table."""
    backend: str | None = None
    """The backend the row names; ``None`` for a model the task asks for itself,
    which any backend that serves it may run."""
    row: int = 0
    """The row's index in its tier, 0 first; 0 for a model the task asks for."""

    def describe(self) -> str:
        """``'claude-opus-5-5' at effort 'high'``, with the row's backend when it has one."""
        on = f" on {self.backend}" if self.backend is not None else ""
        return f"{self.model!r} at effort {self.effort!r}{on}"


@dataclass(frozen=True)
class Request:
    """What a task asks for, resolved against the settings (ADR-0046 section 2)."""

    tier: str | None
    """The tier asked for; ``None`` when the task asks for one model."""
    asks: tuple[Ask, ...]
    """The rows of the tier in order, or the one model asked for."""

    @property
    def exact(self) -> Ask | None:
        """The one model asked for, or ``None`` for a tier."""
        return self.asks[0] if self.tier is None else None


def _queue(settings: Settings) -> object:
    return getattr(settings, "queue", None)


def resolve_request(task: Task, settings: Settings) -> Request | Refusal:
    """What ``task`` asks for, the first that applies winning (ADR-0046 section 2):
    a pinned ``model``; ``tier``; ``model`` mapped by ``[queue].model_as_tier``, else
    as written; ``[queue].default_tier``; :data:`queue.schema.DEFAULT_MODEL`.

    A tier the settings do not define is a :attr:`RefusalCode.TIER_UNDEFINED` refusal.
    """
    queue = _queue(settings)
    if task.pin_model and task.model is not None:
        return _exact(task.model, task)
    if task.tier is not None:
        return _tier(task.tier, "the task's tier", task, settings)
    if task.model is not None:
        mapped = getattr(queue, "model_as_tier", {}).get(task.model)
        if mapped is None:
            return _exact(task.model, task)
        return _tier(mapped, f"[queue].model_as_tier for model {task.model!r}", task, settings)
    default_tier = getattr(queue, "default_tier", None)
    if default_tier is not None:
        return _tier(default_tier, "[queue].default_tier", task, settings)
    return _exact(DEFAULT_MODEL, task)


def _exact(model: str, task: Task) -> Request:
    return Request(tier=None, asks=(Ask(model=model, effort=task.effort),))


def _tier(name: str, source: str, task: Task, settings: Settings) -> Request | Refusal:
    tiers = getattr(settings, "model_tiers", {})
    spec = tiers.get(name)
    if spec is None:
        return Refusal(
            RefusalCode.TIER_UNDEFINED,
            f"task {task.id} asks for tier {name!r} ({source}), which no "
            f"[model_tiers.<name>] defines (the tiers: {', '.join(sorted(tiers)) or 'none'})",
        )
    return Request(
        tier=name,
        asks=tuple(
            Ask(
                model=row.model,
                effort=row.effort.get(task.effort, task.effort),
                backend=row.backend,
                row=i,
            )
            for i, row in enumerate(spec.rows)
        ),
    )


def task_data_rules(task: Task, settings: Settings) -> list[str]:
    """The data rules that govern ``task``'s prompt: its own, else
    ``[queue].default_data_rule``, else none (and :data:`DEFAULT_PROVIDERS` apply)."""
    if task.data_rules:
        return list(task.data_rules)
    default = getattr(_queue(settings), "default_data_rule", None)
    return [default] if default is not None else []


def undefined_data_rule(task: Task, settings: Settings) -> Refusal | None:
    """A :attr:`RefusalCode.DATA_RULE_REFUSED` refusal naming the first data rule of
    ``task`` that no ``[data_rules.<name>]`` defines, or ``None``. An undefined rule
    allows no provider."""
    rules = getattr(settings, "data_rules", {})
    for name in task_data_rules(task, settings):
        if name not in rules:
            return Refusal(
                RefusalCode.DATA_RULE_REFUSED,
                f"data rule {name!r} on the prompt of task {task.id} is not defined by any "
                f"[data_rules.<name>] (the rules: {', '.join(sorted(rules)) or 'none'}), "
                "so it allows no provider",
            )
    return None


def data_rule_refusal(task: Task, provider: str, settings: Settings) -> Refusal | None:
    """Why ``provider`` may not receive ``task``'s prompt, or ``None`` if every rule
    that governs it allows the provider (ADR-0047 section 4)."""
    names = task_data_rules(task, settings)
    if not names:
        if provider in DEFAULT_PROVIDERS:
            return None
        return Refusal(
            RefusalCode.DATA_RULE_REFUSED,
            f"the prompt of task {task.id} has no data rule and [queue].default_data_rule "
            f"is unset, so it may go to {', '.join(sorted(DEFAULT_PROVIDERS))} only, "
            f"not {provider}",
        )
    undefined = undefined_data_rule(task, settings)
    if undefined is not None:
        return undefined
    rules = getattr(settings, "data_rules", {})
    for name in names:
        allowed = rules[name].providers
        if provider not in allowed:
            return Refusal(
                RefusalCode.DATA_RULE_REFUSED,
                f"data rule {name!r} on the prompt of task {task.id} does not allow "
                f"provider {provider!r} (it allows: {', '.join(allowed) or 'none'})",
            )
    return None
