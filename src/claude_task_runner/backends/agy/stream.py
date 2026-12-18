"""Parse ``agy --output-format stream-json`` into the runner's normalised events (ADR-0045).

``agy`` (the Google Antigravity CLI) prints one JSON object per line with an
``event`` of ``init``, ``step_update`` or ``result``. The shapes below are the
ones captured from ``agy`` 1.5.29 (``tests/fixtures/agy``):

* ``init`` carries ``conversation_id``, which is the id ``--resume`` takes.
* ``step_update`` carries a ``step_type`` (``user_input``, ``agent_response``,
  ``tool``) and a ``state`` (``ACTIVE``, ``DONE``, ``ERROR``). A finished
  ``agent_response`` carries ``usage``: ``input_tokens``, ``output_tokens``,
  ``cache_read_tokens`` and ``thinking_tokens``. ``thinking_tokens`` is a part
  of ``output_tokens`` (``total_tokens`` is input plus output), so it is not
  added again. A tool step carries ``tool_name`` and, on ``ERROR``, the reason.
* ``result`` carries ``status`` (``SUCCESS`` or ``ERROR``), ``response``,
  ``num_turns`` and the summed ``usage``. ``agy`` reports no cost. An ``ERROR``
  result carries ``error``; one that names the provider's content safety filter is a
  refusal of the prompt (:data:`CONTENT_FILTER_MARK`, captured from ``agy`` 1.5.29 in
  ``tests/fixtures/agy/content_filter_blocked.ndjson``), which ``agy`` itself has
  already retried and does not retry again (its ``AGY_ERROR`` says
  ``"retryable":false``).

The mapping to the events the dispatcher ticks its heartbeat on: a tool going
``ACTIVE`` and an ``agent_response`` step are model activity
(:class:`AssistantMessageEvent`); a tool going ``DONE`` or ``ERROR`` is its
result coming back (:class:`UserMessageEvent`). An ``event`` or a ``step_type``
this parser does not know is skipped and counted by name, exactly as an unknown
``claude`` event type is, so a format change shows up as drift.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from claude_task_runner.runner.stream import (
    AssistantMessageEvent,
    ResultEvent,
    StreamSummary,
    SystemInitEvent,
    UserMessageEvent,
    add_usage,
    coerce_token_usage,
    count_unusable,
    parse_line,
    skip_unusable_event,
)

SUCCESS_STOP_REASON = "end_turn"
"""The ``stop_reason`` of a ``SUCCESS`` result: the one the dispatcher counts as a
finished run."""

CONTENT_FILTER_MARK = "blocked by content safety filters"
"""What an ``ERROR`` result's ``error`` says when the provider's content filter blocked
every response attempt. In full, from ``agy`` 1.5.29: "agent executor error: generating
and executing: A response attempt was blocked by content safety filters", then a line
"Output retries exhausted after 4 attempts"."""

_KNOWN_QUIET_STEP_TYPES = frozenset({"user_input"})
"""Step types that are known and carry nothing the runner records."""


def _count_unknown(summary: StreamSummary, name: str) -> None:
    summary.skipped_lines += 1
    summary.unknown_event_types[name] = summary.unknown_event_types.get(name, 0) + 1


def _result_event(result: dict[str, Any], summary: StreamSummary) -> ResultEvent:
    status = result.get("status")
    if status is not None and not isinstance(status, str):
        count_unusable(summary, "result.status")
        status = None
    succeeded = status == "SUCCESS"
    error = result.get("error")
    refused = not succeeded and isinstance(error, str) and CONTENT_FILTER_MARK in error
    return ResultEvent(
        stop_reason=SUCCESS_STOP_REASON if succeeded else (status or "unknown").lower(),
        is_error=not succeeded,
        cost_usd=0.0,
        final_usage=coerce_token_usage(result.get("usage"), summary, "result"),
        provider_refusal=error if refused else None,
    )


def parse_lines(
    lines: Iterable[str | bytes], *, summary: StreamSummary | None = None
) -> Iterator[SystemInitEvent | AssistantMessageEvent | UserMessageEvent | ResultEvent]:
    """Yield typed events from ``agy`` stream-json lines.

    ``summary`` is mutated in place before each event is yielded, as
    :func:`runner.stream.parse_lines` does, so the dispatcher can read the session
    id, the usage so far and the final result mid-stream. Blank lines are skipped
    silently; a non-empty line that is not a JSON object is counted.
    """
    if summary is None:
        summary = StreamSummary()

    for raw_line in lines:
        text = (
            raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
        )
        if not text.strip():
            continue
        obj = parse_line(raw_line)
        if obj is None:
            summary.skipped_lines += 1
            continue

        event = obj.get("event")

        if event == "init":
            conversation_id = obj.get("conversation_id")
            if not isinstance(conversation_id, str):
                skip_unusable_event(summary, "init")
                continue
            summary.session_id = conversation_id
            yield SystemInitEvent(session_id=conversation_id)
            continue

        if event == "step_update":
            step = obj.get("step_update")
            if not isinstance(step, dict):
                skip_unusable_event(summary, "step_update")
                continue
            step_type = step.get("step_type")
            if step_type in _KNOWN_QUIET_STEP_TYPES:
                continue
            if step_type == "agent_response":
                if step.get("state") == "DONE" and step.get("usage") is not None:
                    delta = coerce_token_usage(step.get("usage"), summary, "step_update")
                    summary.cumulative_usage = add_usage(summary.cumulative_usage, delta)
                yield AssistantMessageEvent()
            elif step_type == "tool":
                if step.get("state") == "ACTIVE":
                    yield AssistantMessageEvent()
                else:
                    yield UserMessageEvent()
            else:
                name = step_type if isinstance(step_type, str) else f"<{type(step_type).__name__}>"
                _count_unknown(summary, f"step_update/{name}")
            continue

        if event == "result":
            result = obj.get("result")
            if not isinstance(result, dict):
                skip_unusable_event(summary, "result")
                continue
            final = _result_event(result, summary)
            summary.final_result = final
            yield final
            continue

        name = event if isinstance(event, str) else f"<{type(event).__name__}>"
        _count_unknown(summary, name)
