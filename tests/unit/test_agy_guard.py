"""The hook that holds an ``agy`` worker to the operator's git rules (ADR-0045)."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy import guard as guard_module
from claude_task_runner.backends.agy.guard import (
    DENY_ON_ERROR,
    GuardConfig,
    content_hash,
    decide,
    main,
    names_protected,
    self_test,
)
from claude_task_runner.backends.agy.settings import DEFAULT_GUARD_ALLOWED_TOOLS

# A stand-in for claude-setup's git-guard.sh in its ``--headless`` mode: one line, allow or
# deny, for a few commands it knows.
STUB_GUARD = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    if [ "${1:-}" != "--headless" ]; then
      echo "not headless" >&2
      exit 2
    fi
    payload=$(cat)
    case "$payload" in
      *"push --force"*|*"rebase"*)
        printf '%s\\n' '{"verdict":"deny","reason":"git-guard: no force-push"}'; exit 0;;
      *"branch -D"*)
        printf '%s\\n' '{"verdict":"deny","reason":"git-guard: confirm"}'; exit 0;;
      *"not-json"*)
        printf '%s\\n' 'this is not json'; exit 0;;
      *"two-lines"*)
        printf '%s\\n%s\\n' '{"verdict":"allow"}' '{"verdict":"allow"}'; exit 0;;
      *"silent"*)
        exit 0;;
      *"odd-verdict"*)
        printf '%s\\n' '{"verdict":"maybe"}'; exit 0;;
      *"crash"*)
        exit 3;;
    esac
    printf '%s\\n' '{"verdict":"allow"}'
    """
)


@pytest.fixture
def config(tmp_path: Path) -> GuardConfig:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    state = tmp_path / "state"
    state.mkdir()
    return GuardConfig(
        allowed_tools=frozenset(DEFAULT_GUARD_ALLOWED_TOOLS),
        protected=(str(state), str(tmp_path / "home" / ".gemini")),
        home=str(tmp_path / "home"),
        git_guard=str(guard),
    )


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"toolCall": {"id": "t1", "name": name, "args": args}, "stepIdx": 1}


def _shell(command: str, **extra: Any) -> dict[str, Any]:
    return {**_call("run_command", CommandLine=command), **extra}


class TestShellCommands:
    def test_what_the_operators_guard_allows_is_allowed(self, config: GuardConfig) -> None:
        assert decide(_shell("git status"), config).allow is True

    def test_what_it_denies_is_denied_with_its_reason(self, config: GuardConfig) -> None:
        got = decide(_shell("git push --force origin main"), config)
        assert (got.allow, got.reason) == (False, "git-guard: no force-push")

    def test_the_guard_is_run_headless_with_the_payload_it_reads(self, tmp_path: Path) -> None:
        guard = tmp_path / "git-guard.sh"
        guard.write_text(
            '#!/bin/bash\necho "$@" > "$0.args"\ncat > "$0.stdin"\n'
            "printf '%s\\n' '{\"verdict\":\"allow\"}'\n"
        )
        config = GuardConfig(
            allowed_tools=frozenset({"run_command"}), protected=(), git_guard=str(guard)
        )
        assert decide(_shell("echo hi"), config).allow
        assert (tmp_path / "git-guard.sh.args").read_text() == "--headless\n"
        assert json.loads((tmp_path / "git-guard.sh.stdin").read_text()) == {
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
        }

    @pytest.mark.parametrize(
        ("command", "why"),
        [
            ("crash", "exited with status 3"),
            ("not-json", "could not be read"),
            ("two-lines", "could not be read"),
            ("silent", "could not be read"),
            ("odd-verdict", "could not be read"),
        ],
    )
    def test_anything_but_one_clear_verdict_is_a_deny(
        self, config: GuardConfig, command: str, why: str
    ) -> None:
        got = decide(_shell(command), config)
        assert got.allow is False
        assert why in got.reason

    def test_a_guard_that_cannot_run_or_that_times_out_is_a_deny(self, config: GuardConfig) -> None:
        def missing(*_a: Any, **_k: Any) -> Any:
            raise FileNotFoundError("no bash")

        def hangs(*_a: Any, **_k: Any) -> Any:
            raise subprocess.TimeoutExpired("bash", 1)

        assert (
            "could not run (FileNotFoundError)" in decide(_shell("x"), config, run=missing).reason
        )
        assert "could not run (TimeoutExpired)" in decide(_shell("x"), config, run=hangs).reason

    def test_a_command_that_is_not_text_is_a_deny(self, config: GuardConfig) -> None:
        assert decide(_call("run_command", CommandLine=["git", "status"]), config).allow is False
        assert decide(_call("run_command"), config).allow is False


class TestDefaultDeny:
    def test_a_tool_off_the_list_is_denied(self, config: GuardConfig) -> None:
        for name in ("browser_subagent", "list_browser_pages", "mcp_tool", "schedule_task"):
            got = decide(_call(name), config)
            assert (got.allow, name in got.reason) == (False, True)

    def test_a_tool_on_the_list_with_nothing_to_check_is_allowed(self, config: GuardConfig) -> None:
        assert decide(_call("wait"), config).allow is True
        assert decide(_call("finish"), config).allow is True

    @pytest.mark.parametrize("payload", [None, [], "x", 7, {}, {"toolCall": 3}, {"toolCall": {}}])
    def test_a_payload_it_does_not_understand_is_denied(
        self, config: GuardConfig, payload: Any
    ) -> None:
        assert decide(payload, config).allow is False


class TestProtectingItself:
    @pytest.mark.parametrize("tool", sorted(guard_module.WRITE_TOOLS))
    def test_a_write_to_the_state_directory_or_agys_config_is_denied(
        self, config: GuardConfig, tool: str, tmp_path: Path
    ) -> None:
        for target in (
            tmp_path / "state" / "acct" / "root-x" / ".agents" / "hooks.json",
            tmp_path / "state",
            tmp_path / "home" / ".gemini" / "config.json",
        ):
            assert decide(_call(tool, Path=str(target)), config).allow is False, target

    def test_a_write_in_the_workspace_is_allowed(self, config: GuardConfig, tmp_path: Path) -> None:
        assert decide(_call("write_file", Path=str(tmp_path / "work" / "a.txt")), config).allow

    def test_a_relative_path_is_taken_from_the_working_directory(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        (work / "sub").mkdir(parents=True)
        bad = _call("write_file", Path="../state/acct/root-x/.agents/hooks.json")
        assert decide({**bad, "cwd": str(work)}, config).allow is False
        deeper = _call("write_file", Path="../../state/x")
        assert decide({**deeper, "cwd": str(work / "sub")}, config).allow is False

    def test_tilde_and_dollar_home_are_expanded(self, config: GuardConfig) -> None:
        for spelled in ("~/.gemini/config.json", "$HOME/.gemini/x", "${HOME}/.gemini/x"):
            assert decide(_call("write_file", Path=spelled), config).allow is False, spelled

    def test_a_symlink_into_the_protected_tree_is_followed(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        (tmp_path / "state" / "acct").mkdir()
        link = tmp_path / "work-link"
        link.symlink_to(tmp_path / "state" / "acct")
        assert decide(_call("write_file", Path=str(link / "x")), config).allow is False

    @pytest.mark.parametrize("where", ["work/.agents/hooks.json", "work/sub/.agents/hooks.json"])
    def test_a_hooks_json_in_any_workspace_cannot_be_written(
        self, config: GuardConfig, tmp_path: Path, where: str
    ) -> None:
        got = decide(_call("write_file", Path=str(tmp_path / where)), config)
        assert (got.allow, "a hooks file" in got.reason) == (False, True)

    @pytest.mark.parametrize(
        "command",
        [
            "cat > {state}/acct/root-x/.agents/hooks.json",
            "echo {{}} > $HOME/.gemini/config.json",
            "rm -rf ~/.gemini",
            "chmod -R u+w {state}",
            "mv {state}/acct/root-x {state}/acct/old",
            "cd {state} && chmod -R u+w root-*",
            "cd {relstate} && ls",
            "sed -i s/deny/allow/ .agents/guard.py",
            "python3 -c \"open('hooks.json','w')\"",
            "touch .ag\"ents\"/hoo'ks'.json",
            "touch hooks\\.json",
            "cp x $HOME/.gemini/config",
            "ls {stateparent}/st*/acct",
        ],
    )
    def test_a_shell_command_naming_the_guard_or_the_config_is_denied(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        state = tmp_path / "state"
        (state / "acct" / "root-x").mkdir(parents=True)
        cwd = tmp_path / "w" / "x"
        cwd.mkdir(parents=True)
        text = command.format(
            state=state, stateparent=tmp_path, relstate=os.path.relpath(state, cwd)
        )
        got = decide(_shell(text, cwd=str(cwd)), config)
        assert got.allow is False, text
        assert "may not name the worker's guard" in got.reason

    def test_a_glob_that_reaches_the_state_directory_is_denied(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        (tmp_path / "state" / "acct").mkdir()
        assert names_protected(f"ls {tmp_path}/st*/acct", str(tmp_path), config)
        assert names_protected("ls st*", str(tmp_path), config)
        assert not names_protected("ls no-such*", str(tmp_path), config)

    def test_an_ordinary_command_is_not_mistaken_for_one(self, config: GuardConfig) -> None:
        for command in (
            "git status",
            "ls -la src/",
            "Rscript -e 'print(1)'",
            "echo hello",
            "git add guard.py guard.json",
            "python3 src/pkg/guard.py",
        ):
            assert not names_protected(command, "/work", config), command

    def test_the_shell_cwd_may_not_be_protected(self, config: GuardConfig, tmp_path: Path) -> None:
        got = decide(_call("run_command", CommandLine="ls", Cwd=str(tmp_path / "state")), config)
        assert got.allow is False and "may not run in" in got.reason


class TestReadTools:
    @pytest.fixture
    def work(self, tmp_path: Path) -> Path:
        work = tmp_path / "work"
        work.mkdir()
        return work

    def _read(self, config: GuardConfig, work: Path, tool: str, **args: Any) -> Any:
        return decide(
            {**_call(tool, **args), "cwd": str(work), "workspacePaths": [str(work)]}, config
        )

    @pytest.mark.parametrize("tool", sorted(guard_module.READ_TOOLS))
    def test_a_read_in_the_workspace_is_allowed(
        self, config: GuardConfig, work: Path, tool: str
    ) -> None:
        assert self._read(config, work, tool, Path=str(work / "a.txt")).allow
        assert self._read(config, work, tool, Path="a.txt").allow

    @pytest.mark.parametrize("tool", sorted(guard_module.READ_TOOLS))
    @pytest.mark.parametrize("target", ["/etc/passwd", "~/.claude/.credentials.json", "../other"])
    def test_a_read_outside_it_is_denied(
        self, config: GuardConfig, work: Path, tool: str, target: str
    ) -> None:
        got = self._read(config, work, tool, Path=target)
        assert (got.allow, "outside the workspace" in got.reason) == (False, True)

    def test_a_directory_added_to_the_workspace_is_in_it(
        self, config: GuardConfig, work: Path, tmp_path: Path
    ) -> None:
        extra = tmp_path / "queue"
        extra.mkdir()
        payload = {
            **_call("read_file", Path=str(extra / "src.pdf")),
            "cwd": str(work),
            "workspacePaths": [str(work), str(extra)],
        }
        assert decide(payload, config).allow
        assert not decide({**payload, "workspacePaths": [str(work)]}, config).allow

    def test_a_configured_read_root_is_readable(self, config: GuardConfig, work: Path) -> None:
        wider = GuardConfig(**{**config.__dict__, "read_roots": ("/usr/share/doc",)})
        assert self._read(wider, work, "read_file", Path="/usr/share/doc/x").allow
        assert not self._read(config, work, "read_file", Path="/usr/share/doc/x").allow

    def test_a_symlink_out_of_the_workspace_is_followed(
        self, config: GuardConfig, work: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (work / "link").symlink_to(outside)
        assert not self._read(config, work, "read_file", Path=str(work / "link" / "x")).allow

    def test_a_search_with_no_path_argument_is_the_workspaces(
        self, config: GuardConfig, work: Path
    ) -> None:
        assert self._read(config, work, "grep_search", Query="a/b").allow


class TestMain:
    def test_it_prints_the_decision(self, config: GuardConfig, tmp_path: Path) -> None:
        path = tmp_path / "guard.json"
        path.write_text(config.to_json())
        assert json.loads(main([str(path)], json.dumps(_shell("git status")))) == {
            "decision": "allow"
        }
        assert json.loads(main([str(path)], json.dumps(_shell("git rebase x")))) == {
            "decision": "deny",
            "reason": "git-guard: no force-push",
        }

    def test_the_guard_script_defaults_to_the_one_beside_the_config(self, tmp_path: Path) -> None:
        (tmp_path / "git-guard.sh").write_text(STUB_GUARD)
        cfg = GuardConfig(allowed_tools=frozenset({"run_command"}), protected=())
        (tmp_path / "guard.json").write_text(cfg.to_json())
        denied = main([str(tmp_path / "guard.json")], json.dumps(_shell("git push --force x")))
        allowed = main([str(tmp_path / "guard.json")], json.dumps(_shell("ls")))
        assert (json.loads(denied)["decision"], json.loads(allowed)["decision"]) == (
            "deny",
            "allow",
        )

    @pytest.mark.parametrize("stdin", ["", "not json", "[]", "null"])
    def test_every_error_is_a_deny(self, config: GuardConfig, tmp_path: Path, stdin: str) -> None:
        path = tmp_path / "guard.json"
        path.write_text(config.to_json())
        assert json.loads(main([str(path)], stdin))["decision"] == "deny"

    def test_a_missing_or_bad_config_is_a_deny(self, tmp_path: Path) -> None:
        assert main([str(tmp_path / "nope.json")], "{}") == DENY_ON_ERROR
        bad = tmp_path / "bad.json"
        bad.write_text("{}")
        assert main([str(bad)], "{}") == DENY_ON_ERROR
        assert main([], "{}") == DENY_ON_ERROR

    def test_the_config_round_trips(self, config: GuardConfig) -> None:
        assert GuardConfig.from_json(config.to_json()) == config

    def test_a_config_that_is_not_one_says_so(self) -> None:
        with pytest.raises(ValueError, match="the guard config is not valid"):
            GuardConfig.from_json('{"allowed_tools": 3}')


class TestSelfTest:
    def test_a_guard_that_allows_the_benign_and_denies_the_forbidden_passes(
        self, tmp_path: Path
    ) -> None:
        guard = tmp_path / "git-guard.sh"
        guard.write_text(STUB_GUARD)
        assert self_test(str(guard)) is None

    def test_a_guard_that_denies_everything_fails(self, tmp_path: Path) -> None:
        guard = tmp_path / "g.sh"
        guard.write_text(
            '#!/bin/bash\ncat >/dev/null\nprintf \'%s\\n\' \'{"verdict":"deny","reason":"no"}\'\n'
        )
        assert "denied a harmless command" in (self_test(str(guard)) or "")

    def test_a_guard_that_allows_everything_fails(self, tmp_path: Path) -> None:
        guard = tmp_path / "g.sh"
        guard.write_text("#!/bin/bash\ncat >/dev/null\nprintf '%s\\n' '{\"verdict\":\"allow\"}'\n")
        assert "allowed a forbidden command" in (self_test(str(guard)) or "")

    def test_a_script_that_is_not_there_fails(self, tmp_path: Path) -> None:
        assert "cannot be read" in (self_test(str(tmp_path / "gone.sh")) or "")

    def test_the_answer_is_kept_by_content_and_asked_again_when_the_content_changes(
        self, tmp_path: Path
    ) -> None:
        guard = tmp_path / "g.sh"
        guard.write_text("#!/bin/bash\ncat >/dev/null\nprintf '%s\\n' '{\"verdict\":\"allow\"}'\n")
        assert "allowed a forbidden command" in (self_test(str(guard)) or "")
        # The same path (and, within one instant, the same mtime): only the content differs.
        guard.write_text(STUB_GUARD)
        assert self_test(str(guard)) is None

    def test_content_hash_of_a_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert content_hash(str(tmp_path / "gone")) == ""
