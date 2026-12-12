"""The hook that holds an ``agy`` worker to the operator's git rules (ADR-0045)."""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy.guard import (
    DENY_ON_ERROR,
    GuardConfig,
    decide,
    main,
)
from claude_task_runner.backends.agy.settings import DEFAULT_GUARD_ALLOWED_TOOLS

# A stand-in for claude-setup's git-guard.sh: it reads the payload that script
# reads and prints the decision it prints, for a few commands it knows.
STUB_GUARD = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    payload=$(cat)
    case "$payload" in
      *"push --force"*|*"rebase"*)
        printf '%s\\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"git-guard: no force-push"}}';;
      *"branch -D"*)
        printf '%s\\n' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"git-guard: confirm"}}';;
      *"not-json"*)
        printf '%s\\n' 'this is not json';;
      *"crash"*)
        exit 3;;
    esac
    exit 0
    """
)


@pytest.fixture
def config(tmp_path: Path) -> GuardConfig:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    root = tmp_path / "root"
    root.mkdir()
    return GuardConfig(
        git_guard=str(guard),
        allowed_tools=frozenset(DEFAULT_GUARD_ALLOWED_TOOLS),
        protected=(str(root), str(tmp_path / "home" / ".gemini")),
    )


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"toolCall": {"id": "t1", "name": name, "args": args}, "stepIdx": 1}


def _shell(command: str) -> dict[str, Any]:
    return _call("run_command", CommandLine=command)


class TestShellCommands:
    @pytest.mark.parametrize("command", ["git status", "git add -A && git commit -m x", "ls -la"])
    def test_a_command_the_operators_guard_has_no_opinion_on_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert decide(_shell(command), config).allow is True

    @pytest.mark.parametrize("command", ["git push --force origin x", "git rebase main"])
    def test_a_command_the_guard_denies_is_denied_with_its_reason(
        self, config: GuardConfig, command: str
    ) -> None:
        got = decide(_shell(command), config)
        assert (got.allow, got.reason) == (False, "git-guard: no force-push")

    def test_an_ask_is_a_deny_because_a_headless_worker_has_nobody_to_ask(
        self, config: GuardConfig
    ) -> None:
        got = decide(_shell("git branch -D old"), config)
        assert (got.allow, got.reason) == (False, "git-guard: confirm")

    def test_a_guard_that_crashes_or_prints_nonsense_denies(self, config: GuardConfig) -> None:
        crash = decide(_shell("do a crash"), config)
        assert (crash.allow, crash.reason) == (False, "the git guard exited with status 3")
        junk = decide(_shell("say not-json"), config)
        assert (junk.allow, junk.reason) == (False, "the git guard's answer could not be read")

    def test_a_guard_that_cannot_run_denies(self, config: GuardConfig) -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise OSError("no bash")

        got = decide(_shell("git status"), config, run=broken)
        assert (got.allow, got.reason) == (False, "the git guard could not run (OSError)")

    def test_a_guard_that_times_out_denies(self, config: GuardConfig) -> None:
        def slow(*args: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired("bash", 10)

        assert decide(_shell("git status"), config, run=slow).allow is False

    def test_the_guard_is_given_the_payload_it_reads_under_claude_code(
        self, config: GuardConfig
    ) -> None:
        seen: dict[str, Any] = {}

        def spy(cmd: list[str], **kwargs: Any) -> Any:
            seen["cmd"], seen["input"] = cmd, json.loads(kwargs["input"])
            seen["timeout"] = kwargs["timeout"]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        decide(_shell("git log"), config, run=spy)
        assert seen["cmd"] == ["bash", config.git_guard]
        assert seen["input"] == {"tool_name": "Bash", "tool_input": {"command": "git log"}}
        assert seen["timeout"] == config.timeout_s < 30  # agy ends a hook at 30 s

    def test_a_missing_command_line_denies(self, config: GuardConfig) -> None:
        assert decide(_call("run_command"), config).allow is False
        assert decide(_call("run_command", CommandLine=7), config).allow is False


class TestTools:
    def test_a_tool_outside_the_list_is_denied_by_default(self, config: GuardConfig) -> None:
        for name in (
            "browser_subagent",
            "call_mcp_tool",
            "schedule",
            "invoke_subagent",
            "new_tool",
        ):
            got = decide(_call(name), config)
            assert (got.allow, got.reason) == (
                False,
                f"the tool {name!r} is not allowed for this worker",
            )

    def test_every_default_tool_is_allowed_when_it_does_nothing_dangerous(
        self, config: GuardConfig
    ) -> None:
        for name in DEFAULT_GUARD_ALLOWED_TOOLS:
            args = (
                {"CommandLine": "git status"} if name == "run_command" else {"Path": "/work/a.txt"}
            )
            assert decide(_call(name, **args), config).allow is True, name

    def test_the_defaults_leave_out_the_tools_that_run_code_or_reach_out(self) -> None:
        for name in ("send_command_input", "notebook_execution", "call_mcp_tool", "run_workflow"):
            assert name not in DEFAULT_GUARD_ALLOWED_TOOLS


class TestSelfProtection:
    def test_a_write_to_the_hook_root_is_denied(self, config: GuardConfig) -> None:
        target = Path(config.protected[0]) / ".agents" / "hooks.json"
        for tool in ("write_file", "edit_file", "replace_file_content", "sed_file"):
            got = decide(_call(tool, Path=str(target)), config)
            assert got.allow is False, tool
            assert "holds the worker's guard" in got.reason

    def test_a_write_through_a_symlink_or_dotdot_is_still_denied(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        root = Path(config.protected[0])
        link = tmp_path / "innocent"
        link.symlink_to(root, target_is_directory=True)
        for sneaky in (str(link / "x"), str(tmp_path / "work" / ".." / "root" / "x")):
            assert decide(_call("write_file", Path=sneaky), config).allow is False

    def test_a_write_to_agys_own_config_is_denied(self, config: GuardConfig) -> None:
        target = Path(config.protected[1]) / "config" / "hooks.json"
        assert decide(_call("write_file", Path=str(target)), config).allow is False

    def test_a_nested_argument_is_checked_too(self, config: GuardConfig) -> None:
        target = str(Path(config.protected[0]) / "x")
        edits = {"Edits": [{"TargetFile": target, "Replacement": "x"}]}
        assert decide(_call("multi_replace_file_content", **edits), config).allow is False

    def test_a_write_elsewhere_is_allowed(self, config: GuardConfig, tmp_path: Path) -> None:
        assert (
            decide(_call("write_file", Path=str(tmp_path / "work" / "a.R")), config).allow is True
        )

    def test_reading_the_guard_is_not_a_write(self, config: GuardConfig) -> None:
        target = Path(config.protected[0]) / ".agents" / "hooks.json"
        assert decide(_call("view_file", Path=str(target)), config).allow is True

    @pytest.mark.parametrize(
        "command",
        [
            "echo '{}' > .agents/hooks.json",
            "rm -rf ~/.gemini/config",
            "chmod u+w ROOT/.agents/guard.json",
            "sed -i s/deny/allow/ /home/u/.gemini/config/hooks.json",
        ],
    )
    def test_a_command_naming_the_guard_is_denied_before_the_operators_guard_sees_it(
        self, config: GuardConfig, command: str
    ) -> None:
        got = decide(_shell(command.replace("ROOT", config.protected[0])), config)
        assert (got.allow, got.reason) == (
            False,
            "a shell command may not name the worker's guard or agy's config",
        )


class TestPayloads:
    @pytest.mark.parametrize(
        "payload", [None, [], "x", {}, {"toolCall": 3}, {"toolCall": {"name": 1}}]
    )
    def test_a_payload_it_cannot_read_is_denied(self, config: GuardConfig, payload: Any) -> None:
        assert decide(payload, config).allow is False

    def test_a_call_with_no_args_is_judged_on_its_name(self, config: GuardConfig) -> None:
        assert decide({"toolCall": {"name": "list_dir"}}, config).allow is True


class TestHookEntryPoint:
    def _write(self, config: GuardConfig, tmp_path: Path) -> Path:
        path = tmp_path / "guard.json"
        path.write_text(config.to_json())
        return path

    def test_the_config_round_trips(self, config: GuardConfig) -> None:
        assert GuardConfig.from_json(config.to_json()) == config

    def test_it_prints_one_json_line_for_each_decision(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        path = self._write(config, tmp_path)
        allow = main([str(path)], json.dumps(_shell("git status")))
        deny = main([str(path)], json.dumps(_shell("git push --force")))
        assert json.loads(allow) == {"decision": "allow"}
        assert json.loads(deny) == {"decision": "deny", "reason": "git-guard: no force-push"}

    @pytest.mark.parametrize("stdin", ["", "not json", "[]"])
    def test_it_denies_on_a_payload_it_cannot_read(
        self, config: GuardConfig, tmp_path: Path, stdin: str
    ) -> None:
        assert main([str(self._write(config, tmp_path))], stdin) in (
            DENY_ON_ERROR,
            json.dumps({"decision": "deny", "reason": "the hook payload is not an object"}),
        )

    @pytest.mark.parametrize("text", ["{", "[]", "{}", '{"git_guard": 1}', "9" * 5000])
    def test_a_config_that_is_not_one_is_a_value_error_naming_it(self, text: str) -> None:
        with pytest.raises(ValueError, match=r"the guard config is not valid"):
            GuardConfig.from_json(text)

    def test_it_denies_when_its_config_is_missing_or_broken(self, tmp_path: Path) -> None:
        stdin = json.dumps(_shell("git status"))
        assert main([str(tmp_path / "nope.json")], stdin) == DENY_ON_ERROR
        broken = tmp_path / "broken.json"
        broken.write_text("{")
        assert main([str(broken)], stdin) == DENY_ON_ERROR
        assert main([], stdin) == DENY_ON_ERROR

    def test_the_deny_it_prints_on_error_is_one_agy_reads_as_a_deny(self) -> None:
        assert json.loads(DENY_ON_ERROR)["decision"] == "deny"
