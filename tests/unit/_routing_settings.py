"""The settings a task's routing reads, for a ``SimpleNamespace`` settings double.

Routing reads ``[queue]``, ``[model_tiers]`` and ``[data_rules]`` from every
settings object (ADR-0046, ADR-0047 section 4); a double built for another
concern spreads :data:`ROUTING` in to get the shipped defaults: no tiers, and
no data rules, so a task's prompt may go to anthropic only.
"""

from __future__ import annotations

from typing import Any

from claude_task_runner.config.schema import QueueSettings

ROUTING: dict[str, Any] = {"queue": QueueSettings(), "model_tiers": {}, "data_rules": {}}
