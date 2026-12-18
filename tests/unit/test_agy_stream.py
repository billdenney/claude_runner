"""``agy`` stream-json read as the runner's events (ADR-0045).

The fixtures are real ``agy`` 1.5.29 output (``tests/fixtures/agy``, captured from
trivial prompts in empty directories), with the working directory and the
conversation ids made generic.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_task_runner.backends.agy.stream import SUCCESS_STOP_REASON, parse_lines
from claude_task_runner.queue.schema import TokenUsage
from claude_task_runner.runner.stream import (
    AssistantMessageEvent,
    ResultEvent,
    StreamSummary,
    SystemInitEvent,
    UserMessageEvent,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "agy"
CONVERSATION = "00000000-0000-4000-8000-000000000001"


def _parse(name: str) -> tuple[list[object], StreamSummary]:
    summary = StreamSummary()
    events = list(parse_lines((FIXTURES / name).read_text().splitlines(), summary=summary))
    return events, summary


def test_a_plain_reply() -> None:
    events, summary = _parse("reply_ok.ndjson")
    # init, the streamed delta and the finished step (two agent_response steps),
    # then the result; user_input is known and silent.
    assert [type(e) for e in events] == [
        SystemInitEvent,
        AssistantMessageEvent,
        AssistantMessageEvent,
        ResultEvent,
    ]
    assert summary.session_id == CONVERSATION
    assert summary.cumulative_usage == TokenUsage(
        input_tokens=9950, output_tokens=18, cache_read_tokens=0, cache_creation_tokens=0
    )
    assert summary.final_result == ResultEvent(
        stop_reason=SUCCESS_STOP_REASON,
        is_error=False,
        cost_usd=0.0,
        final_usage=summary.cumulative_usage,
    )
    assert (summary.skipped_lines, summary.unknown_event_types, summary.unusable_values) == (
        0,
        {},
        {},
    )


def test_thinking_tokens_are_part_of_the_output_not_added_again() -> None:
    _, summary = _parse("reply_ok.ndjson")
    raw = [json.loads(line) for line in (FIXTURES / "reply_ok.ndjson").read_text().splitlines()]
    usage = raw[-1]["result"]["usage"]
    assert usage["thinking_tokens"] == 16
    assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]
    assert summary.cumulative_usage.output_tokens == usage["output_tokens"]


def test_a_tool_call_ticks_the_heartbeat_when_it_starts_and_when_it_returns() -> None:
    events, summary = _parse("write_file.ndjson")
    assert [type(e) for e in events] == [
        SystemInitEvent,
        AssistantMessageEvent,  # the model's first step
        AssistantMessageEvent,  # the tool going ACTIVE
        UserMessageEvent,  # the tool going DONE
        AssistantMessageEvent,
        AssistantMessageEvent,
        ResultEvent,
    ]
    # Usage is the sum of the finished steps and equals the result's total.
    assert summary.final_result is not None
    assert summary.cumulative_usage == summary.final_result.final_usage
    assert summary.cumulative_usage.input_tokens == 9961 + 2269
    assert summary.cumulative_usage.cache_read_tokens == 7912


def test_a_tool_the_hook_denied_returns_as_a_user_side_event() -> None:
    events, summary = _parse("hook_denied.ndjson")
    assert UserMessageEvent in {type(e) for e in events}
    assert summary.final_result is not None
    assert summary.final_result.is_error is False


def test_a_headless_permission_refusal_is_an_end_turn_with_no_work() -> None:
    # agy exits 0 with SUCCESS and an empty response; the output gate (ADR-0020)
    # is what notices that nothing was produced.
    _, summary = _parse("permission_denied.ndjson")
    assert summary.final_result is not None
    assert (summary.final_result.stop_reason, summary.final_result.is_error) == (
        SUCCESS_STOP_REASON,
        False,
    )
    raw = (FIXTURES / "permission_denied.ndjson").read_text()
    assert '"response":""' in raw.replace(" ", "")
    assert "jetski: no output produced" in (FIXTURES / "permission_denied.stderr.txt").read_text()


def test_an_error_result_is_an_error_run() -> None:
    events, summary = _parse("error_invalid_model.ndjson")
    assert [type(e) for e in events] == [ResultEvent]
    assert summary.final_result == ResultEvent(
        stop_reason="error", is_error=True, cost_usd=0.0, final_usage=TokenUsage()
    )
    assert "invalid model selection" in (FIXTURES / "error_invalid_model.stderr.txt").read_text()


class TestRobustness:
    def test_blank_lines_are_silent_and_junk_is_counted(self) -> None:
        summary = StreamSummary()
        events = list(parse_lines(["", "   ", "not json", "[1]", b"\xff\xfe"], summary=summary))
        assert events == []
        assert summary.skipped_lines == 3

    @pytest.mark.parametrize(
        ("line", "unknown"),
        [
            ('{"event":"telemetry"}', {"telemetry": 1}),
            ('{"event":7}', {"<int>": 1}),
            ('{"no_event":true}', {"<NoneType>": 1}),
            (
                '{"event":"step_update","step_update":{"step_type":"subagent"}}',
                {"step_update/subagent": 1},
            ),
            ('{"event":"step_update","step_update":{}}', {"step_update/<NoneType>": 1}),
        ],
    )
    def test_an_event_it_does_not_know_is_counted_by_name(
        self, line: str, unknown: dict[str, int]
    ) -> None:
        summary = StreamSummary()
        assert list(parse_lines([line], summary=summary)) == []
        assert summary.unknown_event_types == unknown
        assert summary.skipped_lines == 1

    @pytest.mark.parametrize(
        ("line", "kind"),
        [
            ('{"event":"init"}', "init"),
            ('{"event":"init","conversation_id":5}', "init"),
            ('{"event":"step_update","step_update":"x"}', "step_update"),
            ('{"event":"result","result":"x"}', "result"),
        ],
    )
    def test_a_known_event_without_what_the_runner_needs_is_counted(
        self, line: str, kind: str
    ) -> None:
        summary = StreamSummary()
        assert list(parse_lines([line], summary=summary)) == []
        assert summary.unusable_event_types == {kind: 1}
        assert summary.skipped_lines == 1

    def test_a_token_count_it_cannot_use_is_replaced_and_counted(self) -> None:
        line = json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "state": "DONE",
                    "usage": {"input_tokens": "many", "output_tokens": 3},
                },
            }
        )
        summary = StreamSummary()
        assert [type(e) for e in parse_lines([line], summary=summary)] == [AssistantMessageEvent]
        assert summary.cumulative_usage == TokenUsage(output_tokens=3)
        assert summary.unusable_values == {"step_update.usage.input_tokens": 1}

    def test_a_status_it_does_not_know_is_an_error_named_after_it(self) -> None:
        summary = StreamSummary()
        line = '{"event":"result","result":{"status":"CANCELLED"}}'
        (event,) = parse_lines([line], summary=summary)
        assert event == ResultEvent(
            stop_reason="cancelled", is_error=True, cost_usd=0.0, final_usage=TokenUsage()
        )

    def test_a_status_that_is_not_text_is_counted_and_an_error(self) -> None:
        summary = StreamSummary()
        (event,) = parse_lines(['{"event":"result","result":{"status":3}}'], summary=summary)
        assert isinstance(event, ResultEvent)
        assert (event.stop_reason, event.is_error) == ("unknown", True)
        assert summary.unusable_values == {"result.status": 1}

    def test_the_summary_can_be_read_mid_stream(self) -> None:
        summary = StreamSummary()
        stream = parse_lines(
            (FIXTURES / "reply_ok.ndjson").read_text().splitlines(), summary=summary
        )
        assert isinstance(next(stream), SystemInitEvent)
        assert summary.session_id == CONVERSATION
        assert summary.final_result is None


def test_a_response_the_content_filter_blocked_is_a_provider_refusal() -> None:
    """Captured from a real run that the provider's content safety filter refused on its
    first response; the result's error is the refusal, word for word."""
    _events, summary = _parse("content_filter_blocked.ndjson")
    assert summary.final_result is not None
    assert summary.final_result.is_error
    assert summary.final_result.provider_refusal == (
        "agent executor error: generating and executing: A response attempt was blocked "
        "by content safety filters\nOutput retries exhausted after 4 attempts"
    )
    stderr = (FIXTURES / "content_filter_blocked.stderr.txt").read_text()
    assert '"retryable":false' in stderr


@pytest.mark.parametrize(
    "name", ["error_invalid_model.ndjson", "permission_denied.ndjson", "reply_ok.ndjson"]
)
def test_other_results_are_no_provider_refusal(name: str) -> None:
    _events, summary = _parse(name)
    assert summary.final_result is not None
    assert summary.final_result.provider_refusal is None


def test_a_successful_result_naming_the_filter_is_no_refusal() -> None:
    line = json.dumps(
        {
            "event": "result",
            "result": {"status": "SUCCESS", "error": "blocked by content safety filters"},
        }
    )
    events = list(parse_lines([line]))
    assert isinstance(events[0], ResultEvent)
    assert events[0].provider_refusal is None
