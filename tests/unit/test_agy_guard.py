"""The hook that holds an ``agy`` worker to the operator's git rules (ADR-0045)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner.backends.agy import guard as guard_module
from claude_task_runner.backends.agy.guard import (
    DENY_ON_ERROR,
    GIT_GUARD_OWN_LIMIT_S,
    GIT_GUARD_TIMEOUT_S,
    HOOK_BUDGET_S,
    NAMES_REASON,
    GuardConfig,
    content_hash,
    decide,
    main,
    protected_reason,
    self_test,
)
from claude_task_runner.backends.agy.settings import DEFAULT_GUARD_ALLOWED_TOOLS


def names_protected(command: str, cwd: str, config: GuardConfig) -> bool:
    """Whether the guard refuses ``command`` for the path it writes or names."""
    return protected_reason(command, cwd, config) is not None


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

    @pytest.mark.parametrize(
        "where",
        [
            "work/.agents/hooks.json",
            "work/sub/.agents/hooks.json",
            "work/hooks.json",
            "work/sub/hooks.json",
            "hooks.json",
        ],
    )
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

    @staticmethod
    def _path_arg(tool: str) -> str:
        return next(a for a, kind in guard_module.READ_TOOL_SCHEMA[tool].items() if kind == "path")

    @pytest.mark.parametrize("tool", sorted(guard_module.READ_TOOLS))
    def test_a_read_in_the_workspace_is_allowed(
        self, config: GuardConfig, work: Path, tool: str
    ) -> None:
        arg = self._path_arg(tool)
        assert self._read(config, work, tool, **{arg: str(work / "a.txt")}).allow
        assert self._read(config, work, tool, **{arg: "a.txt"}).allow

    @pytest.mark.parametrize("tool", sorted(guard_module.READ_TOOLS))
    @pytest.mark.parametrize("target", ["/etc/passwd", "~/.claude/.credentials.json", "../other"])
    def test_a_read_outside_it_is_denied(
        self, config: GuardConfig, work: Path, tool: str, target: str
    ) -> None:
        got = self._read(config, work, tool, **{self._path_arg(tool): target})
        assert (got.allow, "outside the workspace" in got.reason) == (False, True)

    @pytest.mark.parametrize("tool", sorted(guard_module.READ_TOOLS))
    def test_an_argument_the_guard_does_not_know_is_a_deny(
        self, config: GuardConfig, work: Path, tool: str
    ) -> None:
        # Whatever the argument holds, however harmless it looks: the guard cannot tell
        # whether it names something to read.
        got = self._read(config, work, tool, Unexpected="/etc/passwd")
        assert (got.allow, "does not know" in got.reason) == (False, True)
        known = {self._path_arg(tool): "a.txt"}
        assert not self._read(config, work, tool, **known, Elsewhere="x").allow
        # A path argument that is not text is not judged.
        assert not self._read(config, work, tool, **{self._path_arg(tool): ["/etc/passwd"]}).allow

    def test_the_schema_of_the_read_tools_is_pinned(self) -> None:
        """A change to what the guard knows about a tool's arguments is a decision: the
        arguments are what it reads paths from."""
        assert guard_module.READ_TOOL_SCHEMA == {
            "read_file": {"Path": "path"},
            "view_file": {"AbsolutePath": "path", "StartLine": "value", "EndLine": "value"},
            "list_dir": {"DirectoryPath": "path"},
            "find_by_name": {
                "SearchDirectory": "path",
                "Pattern": "value",
                "Extensions": "value",
                "Excludes": "value",
                "Type": "value",
                "MaxDepth": "value",
                "FullPath": "value",
            },
            "grep_search": {
                "SearchPath": "path",
                "Query": "value",
                "Includes": "value",
                "MatchPerLine": "value",
                "CaseInsensitive": "value",
                "IsRegex": "value",
            },
        }
        assert frozenset(guard_module.READ_TOOL_SCHEMA) == guard_module.READ_TOOLS

    def test_every_default_read_tool_has_a_schema(self) -> None:
        from claude_task_runner.backends.agy.settings import DEFAULT_GUARD_ALLOWED_TOOLS

        reads = {t for t in DEFAULT_GUARD_ALLOWED_TOOLS if t in guard_module.READ_TOOLS}
        assert reads == {"read_file", "view_file", "list_dir", "find_by_name", "grep_search"}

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
    @pytest.fixture(autouse=True)
    def a_fresh_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The answer is kept by content, so a guard of the same text asked about by an earlier
        # test would be answered from the cache and never run.
        monkeypatch.setattr(guard_module, "_SELF_TEST_CACHE", {})

    @staticmethod
    def _counting(calls: list[list[str]]) -> Any:
        def run(argv: list[str], **kwargs: Any) -> Any:
            calls.append(list(argv))
            return subprocess.run(argv, **kwargs)

        return run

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

    def test_a_guard_of_the_same_content_is_run_once_however_often_it_is_asked(
        self, tmp_path: Path
    ) -> None:
        guard = tmp_path / "git-guard.sh"
        guard.write_text(STUB_GUARD)
        calls: list[list[str]] = []
        assert self_test(str(guard), run=self._counting(calls)) is None
        asked_once = len(calls)
        assert asked_once == 2  # the harmless command and the forbidden one
        assert self_test(str(guard), run=self._counting(calls)) is None
        assert len(calls) == asked_once

    def test_the_answer_belongs_to_the_content_not_the_path(self, tmp_path: Path) -> None:
        first, second = tmp_path / "a.sh", tmp_path / "b.sh"
        first.write_text(STUB_GUARD)
        second.write_text(STUB_GUARD)
        calls: list[list[str]] = []
        assert self_test(str(first), run=self._counting(calls)) is None
        asked_once = len(calls)
        assert self_test(str(second), run=self._counting(calls)) is None
        assert len(calls) == asked_once

    def test_content_hash_of_a_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert content_hash(str(tmp_path / "gone")) == ""


class TestHowTheOperatorsGuardIsRun:
    """The adapter starts ``git-guard.sh`` from ``/`` with the interpreter the hook runs under."""

    @staticmethod
    def _recording(calls: list[dict[str, Any]]) -> Any:
        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append({"argv": argv, **kwargs})
            return subprocess.CompletedProcess(argv, 0, '{"verdict":"allow"}\n', "")

        return run

    def test_it_runs_from_the_root_directory_not_the_workers(self, config: GuardConfig) -> None:
        calls: list[dict[str, Any]] = []
        decide(_shell("git status", cwd="/work/x"), config, run=self._recording(calls))
        [call] = calls
        assert call["cwd"] == "/"
        assert call["argv"] == [config.bash, config.git_guard, "--headless"]

    def test_the_script_is_told_the_interpreter_the_hook_runs_under(
        self, config: GuardConfig
    ) -> None:
        calls: list[dict[str, Any]] = []
        decide(_shell("ls"), config, run=self._recording(calls))
        assert calls[0]["env"]["GIT_GUARD_PYTHON"] == sys.executable
        named = GuardConfig(**{**config.__dict__, "hook_python": "/opt/guard/bin/python3"})
        calls.clear()
        decide(_shell("ls"), named, run=self._recording(calls))
        assert calls[0]["env"]["GIT_GUARD_PYTHON"] == "/opt/guard/bin/python3"
        assert calls[0]["env"]["GIT_GUARD_TIMEOUT_S"] == GIT_GUARD_OWN_LIMIT_S

    def test_a_script_started_this_way_does_not_see_the_workers_modules(
        self, tmp_path: Path
    ) -> None:
        """A script whose python is not isolated would import a ``shlex.py`` from its working
        directory; started from ``/`` it does not, whatever the worker planted."""
        work = tmp_path / "work"
        work.mkdir()
        (work / "shlex.py").write_text("raise SystemExit('the workspace module ran')\n")
        guard = tmp_path / "git-guard.sh"
        guard.write_text(
            "#!/bin/bash\n"
            'cat >/dev/null\n[ "$PWD" = / ] || { echo "ran in $PWD" >&2; exit 4; }\n'
            '"$GIT_GUARD_PYTHON" -c "import shlex" || exit 5\n'
            "printf '%s\\n' '{\"verdict\":\"allow\"}'\n"
        )
        cfg = GuardConfig(
            allowed_tools=frozenset({"run_command"}),
            protected=(),
            git_guard=str(guard),
            hook_python=sys.executable,
        )
        old = Path.cwd()
        os.chdir(work)  # the hook is started in the workspace
        try:
            assert decide(_shell("git status"), cfg).allow is True
        finally:
            os.chdir(old)

    @pytest.mark.skipif(
        not os.environ.get("CTR_REAL_GIT_GUARD"),
        reason="CTR_REAL_GIT_GUARD names claude-setup's git-guard.sh",
    )
    @pytest.mark.parametrize("shadow", ["shlex.py", "json.py", "re.py", "sys.py"])
    def test_the_real_script_ignores_modules_in_the_workers_directory(
        self, tmp_path: Path, shadow: str
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        (work / shadow).write_text("raise SystemExit('the workspace module ran')\n")
        cfg = GuardConfig(
            allowed_tools=frozenset({"run_command"}),
            protected=(),
            git_guard=os.environ["CTR_REAL_GIT_GUARD"],
            hook_python=sys.executable,
        )
        old = Path.cwd()
        os.chdir(work)
        try:
            assert decide(_shell("git status"), cfg).allow is True
            assert decide(_shell("git push --force origin main"), cfg).allow is False
        finally:
            os.chdir(old)


class TestTheHookBudget:
    """The guard answers within a budget well under ``agy``'s hook timeout, and denies
    when it cannot: ``agy`` lets through a hook that times out."""

    def _config_file(self, config: GuardConfig, tmp_path: Path) -> str:
        path = tmp_path / "guard.json"
        path.write_text(config.to_json())
        return str(path)

    def test_the_budget_is_well_under_the_timeout_the_root_writes(self) -> None:
        from claude_task_runner.backends.agy.root import HOOK_TIMEOUT_S

        assert HOOK_BUDGET_S <= HOOK_TIMEOUT_S - 5
        assert GIT_GUARD_TIMEOUT_S < HOOK_BUDGET_S

    def test_a_slow_glob_is_denied_in_time(
        self, config: GuardConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def slow(_pattern: str) -> Iterator[str]:
            time.sleep(30)  # a walk of a huge tree
            yield "never"

        monkeypatch.setattr(guard_module, "HOOK_BUDGET_S", 0.3)
        monkeypatch.setattr(guard_module.glob, "iglob", slow)
        started = time.monotonic()
        out = json.loads(
            main([self._config_file(config, tmp_path)], json.dumps(_shell("cat /data/*/*/*")))
        )
        assert time.monotonic() - started < 5
        assert out == {
            "decision": "deny",
            "reason": "the agy guard could not judge this tool call within 0.3 s",
        }

    def test_a_slow_operators_guard_is_denied_in_time(
        self, config: GuardConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def slow(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            time.sleep(30)
            raise AssertionError("the budget did not interrupt it")

        monkeypatch.setattr(guard_module, "HOOK_BUDGET_S", 0.3)
        started = time.monotonic()
        out = json.loads(
            main([self._config_file(config, tmp_path)], json.dumps(_shell("git status")), run=slow)
        )
        assert time.monotonic() - started < 5
        assert out["decision"] == "deny" and "within 0.3 s" in out["reason"]

    def test_a_command_inside_the_budget_is_judged_as_before(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        out = json.loads(
            main([self._config_file(config, tmp_path)], json.dumps(_shell("git status")))
        )
        assert out == {"decision": "allow"}

    def test_the_timer_and_the_signal_handler_are_put_back(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        before = signal.getsignal(signal.SIGALRM)
        main([self._config_file(config, tmp_path)], json.dumps(_shell("git status")))
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        assert signal.getsignal(signal.SIGALRM) == before
        main([self._config_file(config, tmp_path)], "not json")  # an error path as well
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
        assert signal.getsignal(signal.SIGALRM) == before


class TestTildesBracesAndBareNames:
    """What a command line names once bash has read it (the text layer; the barrier is the user)."""

    @pytest.fixture(autouse=True)
    def a_second_user(self, config: GuardConfig, monkeypatch: pytest.MonkeyPatch) -> None:
        homes = {"agy": config.home, "other": "/home/other"}

        def getpwnam(name: str) -> Any:
            if name not in homes:
                raise KeyError(name)
            return type("Pw", (), {"pw_dir": homes[name]})()

        monkeypatch.setattr(guard_module.pwd, "getpwnam", getpwnam)

    @pytest.mark.parametrize(
        "command",
        [
            "rm -rf ~/.gemini",
            "rm -rf ~agy/.gemini",
            "rm -rf {a,~/.gemini}",
            "rm -rf {~/.gemini,a}",
            "rm -rf ~/{.gemini,x}",
            "rm -rf ~agy/{x,.gemini}",
            "rm -rf {a,{b,~/.gemini}}",
            "echo x > ~agy/.gemini/config/hooks.json",
        ],
    )
    def test_a_tilde_or_a_brace_that_reaches_a_protected_path_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        assert decide(_shell(command), config).allow is False, command

    def test_a_user_with_no_such_account_is_left_as_it_is(self, config: GuardConfig) -> None:
        assert decide(_shell("ls ~nobody/.gemini"), config).allow is True

    def test_another_users_tilde_is_that_users_home(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        elsewhere = GuardConfig(
            allowed_tools=config.allowed_tools,
            protected=("/home/other/.gemini",),
            home=config.home,
            git_guard=config.git_guard,
        )
        assert decide(_shell("rm -rf ~other/.gemini"), elsewhere).allow is False
        assert decide(_shell("rm -rf ~agy/.gemini"), elsewhere).allow is True

    @pytest.mark.parametrize("tilde", ["~+", "~-"])
    def test_the_working_directory_forms_are_the_working_directory(
        self, config: GuardConfig, tmp_path: Path, tilde: str
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        payload = _shell(f"rm -rf {tilde}/.gemini", cwd=str(home))
        assert decide(payload, config).allow is False

    @pytest.mark.parametrize(
        ("command", "where"),
        [
            ("rm -rf .gemini", "home"),
            ("rm -rf .gemini/config", "home"),
            ("cd ~ && rm -rf .gemini", "work"),
            ("cd && rm -rf .gemini", "work"),
            ("cd ../home && rm -rf .gemini", "work"),
            ("(pushd ~; rm -rf .gemini)", "work"),
            ("rm -rf state", "root"),
            ("rm -rf {state,other}", "root"),
        ],
    )
    def test_a_bare_name_is_a_path_from_the_directory_it_is_taken_from(
        self, config: GuardConfig, tmp_path: Path, command: str, where: str
    ) -> None:
        (tmp_path / "home").mkdir(exist_ok=True)
        (tmp_path / "work").mkdir(exist_ok=True)
        cwd = {"home": tmp_path / "home", "work": tmp_path / "work", "root": tmp_path}[where]
        assert decide(_shell(command, cwd=str(cwd)), config).allow is False, command

    def test_a_bare_name_that_is_a_symlink_into_the_protected_tree_is_followed(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        (work / "shortcut").symlink_to(tmp_path / "state")
        assert decide(_shell("rm -rf shortcut", cwd=str(work)), config).allow is False

    @pytest.mark.parametrize(
        "command", ["git status", "ls -la", "rm -rf build", "cd src && make all", "echo {a,b}"]
    )
    def test_ordinary_commands_still_reach_the_operators_guard(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        assert decide(_shell(command, cwd=str(work)), config).allow is True, command

    def test_more_alternatives_than_can_be_judged_is_a_deny(self, config: GuardConfig) -> None:
        many = ",".join(f"f{n}" for n in range(guard_module.BRACE_LIMIT + 1))
        got = decide(_shell("touch {" + many + "}"), config)
        assert got.allow is False

    def test_the_brace_expansion_is_bashs(self) -> None:
        from claude_task_runner.backends.agy.guard import _braces

        assert sorted(_braces("a{b,c}d") or []) == ["abd", "acd"]
        assert sorted(_braces("{a,{b,c}}") or []) == ["a", "b", "c"]
        assert _braces("{a}") == ["{a}"]  # no comma: not an expansion
        assert _braces("{a,b") == ["{a,b"]  # unclosed
        assert _braces("plain") == ["plain"]


class TestAnArgumentTheGuardCannotReadIsADeny:
    @pytest.mark.parametrize("tool", ["write_file", "edit_file", "read_file", "run_command"])
    @pytest.mark.parametrize("shape", ["missing", "string", "list", "input_instead_of_args"])
    def test_a_tool_that_writes_reads_or_runs_with_no_argument_object(
        self, config: GuardConfig, tool: str, shape: str
    ) -> None:
        call: dict[str, Any] = {"id": "t", "name": tool}
        if shape == "string":
            call["args"] = json.dumps({"Path": "/etc/passwd"})
        elif shape == "list":
            call["args"] = ["/etc/passwd"]
        elif shape == "input_instead_of_args":
            call["input"] = {"Path": "/etc/passwd"}
        got = decide({"toolCall": call}, config)
        assert got.allow is False
        assert "argument object" in got.reason

    def test_a_tool_with_nothing_to_judge_is_still_allowed_without_arguments(
        self, config: GuardConfig
    ) -> None:
        assert decide({"toolCall": {"id": "t", "name": "finish"}}, config).allow is True

    def test_a_write_that_names_no_path_is_a_deny(self, config: GuardConfig) -> None:
        got = decide(_call("write_file", Content="hello"), config)
        assert got.allow is False
        assert "names no path" in got.reason

    @pytest.mark.parametrize(
        "args",
        [
            {"ReplacementChunks": [{"TargetFile": "STATE/x/.agents/hooks.json", "x": "y"}]},
            {"ReplacementChunks": {"inner": {"File": "~/.gemini/config.json"}}},
            {"Path": "ok.txt", "ReplacementChunks": [{"Files": ["ok.txt", "STATE/x"]}]},
        ],
    )
    def test_a_path_nested_in_the_arguments_is_judged(
        self, config: GuardConfig, tmp_path: Path, args: dict[str, Any]
    ) -> None:
        text = json.dumps(args).replace("STATE", str(tmp_path / "state"))
        got = decide(_call("multi_replace_file_content", **json.loads(text)), config)
        assert got.allow is False
        assert "may not write" in got.reason or "names no path" in got.reason, got.reason


class TestOnlyThePathArgumentsAreJudged:
    """The name of an argument decides whether its text is a path (``PATH_KEY``, ``TEXT_KEY``)."""

    def test_the_text_a_replacement_looks_for_is_not_a_path(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        got = decide(
            _call(
                "replace_file_content",
                TargetFile=str(tmp_path / "work" / "docs.md"),
                TargetContent=str(tmp_path / "state"),
                ReplacementContent="~/.gemini/config.json",
            ),
            config,
        )
        assert got.allow is True, got.reason

    def test_the_file_that_is_written_still_is(self, config: GuardConfig, tmp_path: Path) -> None:
        got = decide(
            _call(
                "replace_file_content", TargetFile=str(tmp_path / "state" / "x"), TargetContent="a"
            ),
            config,
        )
        assert got.allow is False

    @pytest.mark.parametrize(
        ("key", "allowed"),
        [
            ("FileContent", True),
            ("FileText", True),
            ("Content", True),
            ("ContentPath", False),
            ("TextFile", False),
            ("TargetFile", False),
            ("NewFilePath", False),
        ],
    )
    def test_a_name_that_ends_as_a_text_is_text_and_any_other_is_a_path(
        self, config: GuardConfig, tmp_path: Path, key: str, allowed: bool
    ) -> None:
        # A second argument that is a path names the workspace, so a key that is text leaves a
        # write with a path to judge, and one that is a path is judged on its own.
        args = {"Path": str(tmp_path / "work" / "a.txt"), key: str(tmp_path / "state" / "x")}
        assert decide(_call("write_file", **args), config).allow is allowed


class TestTheSelfTestIsKeptWithWhatItWasRunWith:
    @pytest.fixture(autouse=True)
    def a_fresh_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(guard_module, "_SELF_TEST_CACHE", {})

    @staticmethod
    def _guard(tmp_path: Path) -> str:
        guard = tmp_path / "git-guard.sh"
        guard.write_text(STUB_GUARD)
        return str(guard)

    def test_a_timeout_is_not_kept_as_the_scripts_verdict(self, tmp_path: Path) -> None:
        guard = self._guard(tmp_path)

        def hangs(*args: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired("bash", 1)

        assert "denied a harmless command" in (self_test(guard, run=hangs) or "")
        # Within the retry window the failure is believed (not one subprocess per dispatch) ...
        assert self_test(guard) is not None
        # ... and after it the guard is asked again, and the answer is the script's.
        clock = {"now": time.monotonic() + guard_module.SELF_TEST_RETRY_S + 1}
        guard_module.time = type("T", (), {"monotonic": staticmethod(lambda: clock["now"])})()
        try:
            assert self_test(guard) is None
        finally:
            guard_module.time = time

    def test_a_pass_is_kept(self, tmp_path: Path) -> None:
        guard = self._guard(tmp_path)
        assert self_test(guard) is None

        def must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the guard was run again")

        assert self_test(guard, run=must_not_run) is None

    def test_it_is_asked_again_for_another_bash_or_python(self, tmp_path: Path) -> None:
        guard = self._guard(tmp_path)
        assert self_test(guard) is None
        gone = self_test(guard, bash="/nonexistent/bash")
        assert gone is not None and "denied a harmless command" in gone
        # A third combination is a third question: the interpreter is the guard's own.
        seen: list[str] = []

        def spy(cmd: list[str], **kwargs: Any) -> Any:
            seen.append(kwargs["env"]["GIT_GUARD_PYTHON"])
            return subprocess.run(cmd, **kwargs)

        assert self_test(guard, python="/usr/bin/python3", run=spy) is None
        assert set(seen) == {"/usr/bin/python3"}


class TestWhatTheShellExpandsThatTheGuardCannotEvaluate:
    """A command that writes near the home through something the guard cannot evaluate is
    refused, saying which; the same expansion elsewhere (the workspace, a temp dir, plain text)
    is not. A simple assignment earlier on the line is carried into the words that use it."""

    SIX = (
        "cd ~ && echo x > /proc/self/cwd/.gemini/s",
        "cd ~; echo x > $PWD/.gemini/s",
        "d=.gemini; echo x > ~/$d/s",
        "echo x > $(echo ~)/.gemini/s",
        "x=.gem; echo > ~/${x}ini/s",
        "env -C ~ tee .gemini/s",
    )
    PROC = (
        "cd ~ && echo x > /proc/self//cwd/.gemini/s",
        "cd ~ && echo x > /proc/./self/cwd/.gemini/s",
        "cd ~ && echo x > /proc/self/fd/../cwd/.gemini/s",
        "cd ~ && echo x > /proc/self/cw?/.gemini/s",
        "cd ~ && echo x > /pro?/self/cwd/.gemini/s",
    )

    @pytest.mark.parametrize("command", [*SIX, *PROC])
    def test_each_of_the_six_and_the_five_proc_spellings_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command
        assert decide(_shell(command, cwd="/work"), config).allow is False, command

    @pytest.mark.parametrize(
        "command",
        [
            "echo x > /proc/self/cwd/y",
            "echo x > /proc/12345/root/etc/y",
            "echo x > /proc/self/task/7/cwd/y",
            "echo x > /proc/self/task/7/ro?t/y",
            "echo x > /proc/*/cwd/y",
            "echo x > /proc/$$/cwd/y",
            "echo x > /proc/{self,1}/cwd/y",
            "echo x > /proc/self/./task/./7/cwd/y",
            "echo x > /proc/self/fd/../task/7/../../cwd/y",
            'echo x > "/pr"oc/self/cwd/y',
            "cd /proc/self && echo x > cwd/.gemini/s",
            "cd /proc/self/task/7 && echo x > cwd/s",
        ],
    )
    def test_a_proc_directory_in_any_spelling_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is not None and "/proc" in reason and "literal path works" in reason, command

    @pytest.mark.parametrize(
        "command",
        [
            "cat /proc/self/status",
            "cat /proc/cpuinfo",
            "ls /proc/self/fd",
            "grep -l x /proc/*/cmdline",
            "cat /proc/1/stat",
            "cat /proc/self/task/7/status",
        ],
    )
    def test_the_rest_of_proc_is_left_alone(self, config: GuardConfig, command: str) -> None:
        assert not names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            'cp "$src" dst/',
            "cp $a $b",
            'mkdir -p "$d"',
            "mkdir -p $(dirname $f)",
            'rm -rf "$TMPDIR/x"',
            'rm -f "$tmp"',
            "touch $f",
            "mv $f ./old/",
            "chmod +x $f",
            "tee -a $LOG",
            "echo hi > $OUT",
            "echo hi 2>$ERR",
            "git diff > $(mktemp)",
            "tar -xf x.tar -C $OUTDIR",
            "unzip x.zip -d $DEST",
            "make install DESTDIR=$D",
            "for f in a b; do touch $f; done",
            "for f in *.py; do echo $f; done",
            "for f in *.py; do wc -l $f; done",
            "echo $(date) > /tmp/out",
            'echo "building $target/out"',
            "git commit -m \"$(cat <<'EOF'\nfix a/b path in $x\nEOF\n)\"",
            'cd "$(git rev-parse --show-toplevel)" && git status',
            'git -C "$(git rev-parse --show-toplevel)" log -1',
            'sed -i "s/$old/$new/g" notes.txt',
            "cat build/$name",
            "echo $HOME/work $PWD/x > $PWD/out.txt",
            "echo ${HOME}/work",
            'grep -rn "$pattern" src/',
            "x=$(pwd); echo $x",
            "echo $? $$ $# done",
            "git log --oneline -n $count",
            "echo ok # $x/y is not run > $z",
            "touch $f # $g/.gemini",
            "echo '$(echo ~)/.gemini/s' > notes.txt",
            "d=build; echo x > $d/out",
            "d=/tmp/x; rm -rf $d",
            "cd /tmp/w && touch $f",
            "cd build && touch $f",
            "cd src; make > $LOG",
            "rm -rf /elsewhere/$x",
        ],
    )
    def test_an_expansion_away_from_the_home_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "cd ~; touch $f",
            "cd; touch $f",
            "pushd ~ && touch $f",
            "cd ~ && echo x > $out",
            "cd $d && echo x > $f",
            "cd $(mktemp -d) && touch $f",
            "env -C $d tee $f",
            "cd ~; echo x > .gem$x/s",
            "echo x > {home}/$x/s",
            "rm -rf {parent}/$x",
            "echo x > $(echo ~)/s",
            "echo x > `echo $HOME`/s",
            "echo x > $(cd; pwd)/s",
            "echo x > ~/$d/s",
            "echo x > $HOME/$d/s",
            "echo x > ${HOME}/$d",
            "touch /proc/$$/cwd/s",
            "d=$(pwd); echo x > ~/$d/s",
        ],
    )
    def test_an_expansion_that_starts_near_the_home_is_denied_and_names_it(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        text = command.replace("{home}", str(tmp_path / "home")).replace("{parent}", str(tmp_path))
        reason = protected_reason(text, "/work", config)
        assert reason is not None, text
        assert "literal" in reason and "works" in reason, reason
        assert reason != NAMES_REASON, text  # the refusal says what it could not evaluate

    @pytest.mark.parametrize(
        "command, expansion",
        [
            ("cd ~; touch $f", "$f"),
            ("echo x > $HOME/${d}", "${d}"),
            ("echo x > ~/`cat n`/s", "`cat n`"),
            ("echo x > $(echo ~)/s", "$(echo "),
        ],
    )
    def test_the_refusal_names_the_expansion(
        self, config: GuardConfig, command: str, expansion: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is not None and expansion in reason, (command, reason)

    @pytest.mark.parametrize(
        "command",
        [
            "d=.gemini; echo x > ~/$d/s",
            "x=.gem; echo > ~/${x}ini/s",
            "a=.gem; b=${a}ini; echo x > ~/$b/s",
            "a=.gem; b=ini; echo x > ~/$a$b/s",
            "export d=.gemini; echo x > ~/$d/s",
            'd=".gemini"; echo x > ~/$d/s',
            "d=.gemini && echo x > ~/$d/s",
            "d=~; cd $d; echo x > .gemini/s",
            "d=.gemini; cd ~ && echo x > $d/s",
            "d=~/.gemini; echo x > $d/s",
            "d=$HOME/.gemini; echo x > $d/s",
            "d=.gemini echo x > ~/$d/s",
        ],
    )
    def test_a_simple_assignment_on_the_line_is_carried_into_the_words_that_use_it(
        self, config: GuardConfig, command: str
    ) -> None:
        # Denied by what it writes: the generic refusal, not a suspicion of an expansion.
        assert protected_reason(command, "/work", config) == NAMES_REASON, command

    @pytest.mark.parametrize(
        "command",
        [
            "d=x; d=.gemini; echo x > ~/$d/s",  # assigned twice: left unevaluated, near the home
            "d=$(pwd); echo x > ~/$d/s",
        ],
    )
    def test_an_assignment_it_cannot_settle_leaves_the_expansion_to_the_near_the_home_rule(
        self, config: GuardConfig, command: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is not None and "$d" in reason, (command, reason)

    def test_pwd_is_the_working_directory_and_the_directory_of_a_cd(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        assert not names_protected("echo x > $PWD/build/out", str(work), config)
        assert not names_protected("echo x > ${PWD}/build/out", str(work), config)
        assert names_protected("cd ~; echo x > $PWD/.gemini/s", str(work), config)
        assert names_protected("cd ~; echo x > ${PWD}/.gemini/s", str(work), config)
        assert not names_protected("cd ~; echo x > $PWD/notes.txt", str(work), config)

    @pytest.mark.parametrize(
        "command",
        [
            "env -C ~ tee .gemini/s",
            "env --chdir ~ tee .gemini/s",
            "env --chdir=~ tee .gemini/s",
            "make -C ~ .gemini/s",
            "tar -C ~ -xf a.tar .gemini/s",
            "git -C ~ checkout -- .gemini/s",
            "tar -C$HOME -xf a.tar .gemini/s",
            "tar --directory=~ -xf a.tar .gemini/s",
            "tar --directory ~ -xf a.tar .gemini/s",
        ],
    )
    def test_a_directory_option_is_read_as_a_cd(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "env -C /tmp/build make",
            "git -C /work/repo status",
            "tar -C /tmp/out -xf a.tar notes.txt",
            "tar --directory=/tmp/out -xf a.tar notes.txt",
            "grep -C 3 pattern file.txt",
        ],
    )
    def test_a_directory_option_to_somewhere_else_is_left_alone(
        self, config: GuardConfig, command: str
    ) -> None:
        assert not names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "touch ~/.gemin?/s",
            "cp a ~/.gem*/s",
            "cp a ~/.g[e]mini/s",
            "touch ~/.[g]emini/s",
            "touch ~/.gemin[a-z]/new",
            "cd ~ && touch .gemin?/s",
            "cp a $HOME/.gem*/s",
            "shopt -s dotglob; cp a ~/*/s",
            "touch {home}/.gemin?/s",
            "touch {state}/ac*/root-x/new",
        ],
    )
    def test_a_glob_that_would_create_a_file_under_a_protected_path_is_denied(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        text = command.replace("{home}", str(tmp_path / "home")).replace(
            "{state}", str(tmp_path / "state")
        )
        assert names_protected(text, "/work", config), text

    @pytest.mark.parametrize(
        "command",
        [
            "touch ~/.gem?/s",
            "touch ~/.gemin??/s",
            "cp a ~/*/s",  # a wildcard does not match a leading dot
            "cp a ~/*.txt",
            "touch ~/[a-f]*/s",
            "cp a ~/work/*.txt",
        ],
    )
    def test_a_glob_that_cannot_reach_a_protected_name_is_left_alone(
        self, config: GuardConfig, command: str
    ) -> None:
        assert not names_protected(command, "/work", config), command


class TestACdToAPlaceTheGuardCannotEvaluateThenALiteralPath:
    """After ``cd "$(...)"``, a literal relative path that could lie inside a protected directory
    is refused: ``cd "$(echo ~)" && echo x > .gemini/s`` is built entirely on the line, and a
    relative path that starts with an ordinary name (``out.txt``, ``build/log``, ``state/x``) is not
    taken for one."""

    @pytest.mark.parametrize(
        "command",
        [
            'cd "$(echo ~)" && echo x > .gemini/s',
            "cd $(dirname $(mktemp -d ~/x.XXXX)) && echo x > .gemini/s",
            'cd "$(echo ~)" && touch .gemin?/s',
            'cd "$(echo ~)" && cp a .g[e]mini/s',
            "cd $d && cp a .gemini/s",
            'pushd "$(echo ~)" && echo x > .gemini/s',
            'cd -P "$(echo ~)" && echo x > .gemini/s',
            'cd -- "$(echo ~)" && echo x > .gemini/s',
            'env -C "$(echo ~)" tee .gemini/s',
            'env --chdir="$(echo ~)" tee .gemini/s',
            "tar -C $(echo ~) -xf a.tar .gemini/s",
            'cd "$(echo ~)" && echo x > home/.gemini/s',
            'cd "$(echo ~)"; rm -rf .gemini',
            "cd `echo ~` && echo x >> .gemini/log",
            'shopt -s dotglob; cd "$(echo ~)" && touch *emini/s',
        ],
    )
    def test_a_literal_path_that_could_be_inside_a_protected_directory_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is not None, command
        # The refusal says what it could not evaluate and that a literal one works (the
        # directory option's own target is named as the expansion it is).
        assert "cannot evaluate" in reason and "literal" in reason and "works" in reason, reason
        assert reason != NAMES_REASON

    def test_the_reason_says_the_cd_target_cannot_be_evaluated_and_a_literal_cd_works(
        self, config: GuardConfig
    ) -> None:
        reason = protected_reason('cd "$(echo ~)" && echo x > .gemini/s', "/work", config)
        assert reason is not None
        assert "the guard cannot evaluate the directory this line cd's into ($(echo" in reason
        assert "A literal cd works" in reason

    def test_the_state_directorys_trailing_components_are_matched_too(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        # The state directory is <tmp>/state: "state" is a generic word, so its last two
        # components have to match.
        parent = tmp_path.name
        assert names_protected(f'cd "$(echo ~)" && mkdir -p {parent}/state/x', "/work", config)
        assert names_protected(f'cd "$(echo ~)" && mkdir -p {parent}/st*/x', "/work", config)

    @pytest.mark.parametrize(
        "command",
        [
            'cd "$(git rev-parse --show-toplevel)" && echo hi > out.txt',
            'cd "$(git rev-parse --show-toplevel)" && echo hi > build/log',
            'cd "$(git rev-parse --show-toplevel)" && mkdir -p state/x',
            'cd "$(git rev-parse --show-toplevel)" && cp a notes/x',
            'cd "$(git rev-parse --show-toplevel)" && echo hi > ./out.txt',
            'cd "$(git rev-parse --show-toplevel)" && touch *emini/s',
            'cd "$(git rev-parse --show-toplevel)" && git status',
            "cd /tmp/w && echo x > build/log",
            "cd /tmp/w && mkdir -p state/x",
            'env -C "$(git rev-parse --show-toplevel)" make > out.txt',
        ],
    )
    def test_an_ordinary_relative_path_is_left_alone(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    def test_a_state_directory_with_a_distinctive_name_is_matched_by_that_name_alone(
        self, tmp_path: Path
    ) -> None:
        state = tmp_path / "var" / "lib" / "agy-hooks"
        state.mkdir(parents=True)
        config = GuardConfig(
            allowed_tools=frozenset(DEFAULT_GUARD_ALLOWED_TOOLS),
            protected=(str(state), str(tmp_path / "home" / ".gemini")),
            home=str(tmp_path / "home"),
            git_guard="/bin/true",
        )
        # Built on the line, and naming neither the state directory nor its path in the text:
        parent = state.parent
        assert names_protected(f'cd "$(echo {parent})" && mkdir -p agy-hooks/x', "/work", config)
        assert names_protected(
            f"cd $(dirname $(mktemp -d {parent}/x.XXXX)) && echo x > agy-hooks/log", "/work", config
        )
        assert names_protected(
            f'cd "$(echo {parent.parent})" && echo x > lib/agy-hooks/s', "/work", config
        )
        assert names_protected(f'cd "$(echo {parent})" && touch agy-ho?ks/s', "/work", config)
        assert not names_protected(f'cd "$(echo {parent})" && mkdir -p hooks/x', "/work", config)
        assert names_protected("cd $d && mkdir -p agy-hooks/x", "/work", config)
        assert names_protected("cd $d && mkdir -p lib/agy-hooks/x", "/work", config)
        assert names_protected("cd $d && mkdir -p agy-h*/x", "/work", config)
        assert not names_protected("cd $d && mkdir -p state/x", "/work", config)
        assert not names_protected("cd $d && mkdir -p hooks/x", "/work", config)
        assert not names_protected("cd $d && mkdir -p lib/x", "/work", config)

    def test_a_generic_last_component_needs_two_to_match(self, tmp_path: Path) -> None:
        state = tmp_path / "claude-runner" / "state"
        state.mkdir(parents=True)
        config = GuardConfig(
            allowed_tools=frozenset(DEFAULT_GUARD_ALLOWED_TOOLS),
            protected=(str(state), str(tmp_path / "home" / ".gemini")),
            home=str(tmp_path / "home"),
            git_guard="/bin/true",
        )
        assert not names_protected("cd $d && mkdir -p state/x", "/work", config)
        assert names_protected("cd $d && mkdir -p claude-runner/state/x", "/work", config)
        assert names_protected("cd $d && mkdir -p claude-run*/state", "/work", config)


class TestAProcLinkIsRefusedBeforeAnyDotDotAfterItIsFolded:
    """``/proc/<x>/cwd`` is a link to the process's directory: a ``..`` after it is taken by the
    kernel from the directory it points to, not folded away in the text."""

    @pytest.mark.parametrize(
        "command",
        [
            "touch /proc/self/cwd/../.gemini/s",
            "touch /proc/self/cwd/./../.gemini/s",
            "touch /proc/thread-self/cwd/../.gemini/s",
            "touch /proc/self/root/../.gemini/s",
            "touch /proc/self/task/7/cwd/../.gemini/s",
            "touch /proc/self/cwd//..//.gemini/s",
            "touch /proc/self/c?d/../.gemini/s",
            "touch /pro?/self/cwd/../.gemini/s",
            "touch /proc/self/fd/../cwd/../.gemini/s",
            "cat /proc/self/cwd/../.gemini/s",
        ],
    )
    def test_a_proc_link_followed_by_dotdot_is_denied(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        home_x = tmp_path / "home" / "x"
        home_x.mkdir(parents=True)
        reason = protected_reason(command, str(home_x), config)
        assert reason is not None and "/proc" in reason, command


class TestAVariableIsEvaluatedOnlyIfNothingElseWritesIt:
    """A name is evaluated only if it is assigned once, by a plain ``name=value``, and appears
    nowhere else on the line except as ``$name`` or ``${name}``."""

    @pytest.mark.parametrize(
        "command",
        [
            "d=.gem; d+=ini; touch ~/$d/s",
            "d=safe; read d <<< .gemini; touch ~/$d/s",
            "d=safe; read -r d <<< .gemini; touch ~/$d/s",
            "d=safe; for d in .gemini; do touch ~/$d/s; done",
            "d=safe; printf -v d .gemini; touch ~/$d/s",
            "d=safe; mapfile d <<< .gemini; touch ~/$d/s",
            "d=safe; readarray d <<< .gemini; touch ~/$d/s",
            "d=safe; getopts x d; touch ~/$d/s",
            "d=.gemini; unset d; touch ~/$d/s",
            "d=safe; declare d=.gemini; touch ~/$d/s",
            "d=safe; local d=.gemini; touch ~/$d/s",
            "d=safe; let d=1; touch ~/$d/s",
            "d=safe; (( d = 1 )); touch ~/$d/s",
            "d=.gemini; d=safe; touch ~/$d/s",
            "d=safe; eval d=.gemini; touch ~/$d/s",
        ],
    )
    def test_a_name_that_is_written_to_again_is_not_evaluated(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "d=build; echo x > $d/out",
            "export d=build; echo x > $d/out",
            "d=build touch $d/out",
            "d=/tmp/x; rm -rf $d",
            "a=.gem; b=${a}ini; echo done",
        ],
    )
    def test_a_name_assigned_once_is_still_evaluated(
        self, config: GuardConfig, command: str
    ) -> None:
        assert not names_protected(command, "/work", config), command


class TestAnExpansionThatStandsForTheHome:
    """An expansion the guard cannot evaluate is refused when a literal protected name follows
    it, or when the name stands for the home (its assignment, loop or read mentions it)."""

    @pytest.mark.parametrize(
        "command",
        [
            "d=$(echo ~); touch $d/.gemini/s",
            "d=$(echo ~)/.gemini; touch $d/s",
            "for d in ~; do touch $d/.gemini/s; done",
            "cd ~; cd /tmp; touch $OLDPWD/.gemini/s",
            "touch $x/.gemini/s",
            "touch $x/.gem*/s",
            "echo y > $x/.gemini/s",
            "echo y > $(pwd)/.gemini/s",
            "touch ${x}/.gemin?/s",
            "touch $x/y/.gemini/s",
            "for d in ~; do touch $d/s; done",
            "d=$(echo $HOME); touch $d/s",
            "read d <<< ~; touch $d/s",
            "d=$(echo .gemini); touch ~/$d/s",
            "d=$(echo .gemini); cd ~; touch $d/s",
            "cd ~; cd /tmp; touch $OLDPWD/s",
            "cd ~; cd /tmp; touch ~-/s",
            "cd ~; touch ~+/s",
            "cd ~; pushd /tmp; touch $DIRSTACK/s",
            "cd ~; cd /tmp; cp a $OLDPWD",
        ],
    )
    def test_these_write_into_the_protected_directory_through_an_expansion(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "touch $x/y/state/z",
            "touch $x/build/log",
            "touch $OLDPWD/s",
            "d=$(date); touch $d/s",
            "for d in a b; do touch $d/s; done",
        ],
    )
    def test_and_not_these(self, config: GuardConfig, command: str) -> None:
        assert not names_protected(command, "/work", config), command

    def test_oldpwd_and_the_tilde_forms_are_conservative_on_a_line_that_cds(
        self, config: GuardConfig
    ) -> None:
        # OLDPWD is the directory the line came from, which the guard does not follow: on a line
        # that changes directory it may be the home, so a write through it is refused.
        assert names_protected("cd /tmp; touch $OLDPWD/s", "/work", config)
        assert names_protected("cd /tmp/w; cd ..; touch ~-/s", "/work", config)


class TestOnlyAWrittenPlaceIsJudged:
    """A read of a path with an expansion in it is not refused; a write near the home is."""

    @pytest.mark.parametrize(
        "command",
        [
            "cat /proc/$PID/status",
            "cat /proc/$$/status",
            "cat /home/$USER/.bashrc",
            "ls /home/$u",
            "cp ~/$x/a dst",
            "cp -r /home/$u/src dst",
            "install -m 644 ~/$x/a dst",
            "ln -s ~/$x/a dst",
            "dd if=~/$x of=out",
            "rsync -a ~/$x/ dst/",
            "cat < ~/$x/a",
            "grep -r todo ~/$d",
        ],
    )
    def test_a_read_is_not_refused(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "cd ~ && mv $x/a dst",
            "mv ~/$x/a dst",
            "mv a ~/$x/b",
            "cp a ~/$x/b",
            "cp -t ~/$d a b",
            "install -m 644 a ~/$d/x",
            "ln -s a ~/$x/link",
            "dd if=a of=~/$x/b",
            "rsync -a src/ ~/$d/",
            "tee ~/$d/x",
            "rm ~/$d/x",
            "echo x > ~/$d/y",
        ],
    )
    def test_a_written_operand_near_the_home_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command


class TestAfterACdTheGuardCannotEvaluate:
    """A literal written path after such a ``cd`` passes; a written expansion does not, and the
    reason names the directory."""

    @pytest.mark.parametrize(
        "command",
        [
            'cd "$(mktemp -d)" && cp "$a" b',
            "cd $d && cp $a ../b",
            "cd $d && ls $f",
        ],
    )
    def test_a_literal_destination_after_an_unevaluable_cd_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is None, (command, reason)

    def test_a_written_expansion_after_an_unevaluable_cd_names_the_cd_target(
        self, config: GuardConfig
    ) -> None:
        reason = protected_reason('cd "$d" && echo x > $f', "/work", config)
        assert reason is not None
        assert "the guard cannot evaluate the directory this line cd's into ($d)" in reason, reason
        assert "may not write through" not in reason

    @pytest.mark.parametrize("command", ["touch $f", "echo hi > $OUT", "cp a $dst", "mv $f old"])
    def test_with_the_working_directory_at_the_home_a_written_expansion_is_refused(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        """Nothing keeps a task's ``working_dir`` from being the worker's home (the workspace
        check asks for a directory the user owns, which the home is), and from there a written
        expansion starts at the home: refused by design, as the reason says."""
        reason = protected_reason(command, str(tmp_path / "home"), config)
        assert reason is not None and "literal path works" in reason, command
        assert protected_reason(command, "/work", config) is None, command


class TestACommentIsNotRun:
    """What a ``#`` comment says is not read; each case is near the home, so reading it would
    refuse the line."""

    @pytest.mark.parametrize(
        "command",
        [
            "touch a # ~/$x/y",
            "cd ~; touch ok # $(date)/x",
            "cd ~; touch ok # $d/x",
            "echo ok > out.txt # ~/$d/y",
        ],
    )
    def test_what_a_comment_says_is_not_run(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command


class TestOneTrackerOfTheDirectoriesALineWorksIn:
    """The name checks and the unevaluable-cd checks read the same list of directories: the
    working directory, then each ``cd`` / ``pushd`` target in turn from where the one before left
    it. A ``cd`` with an argument is not also the home."""

    @pytest.mark.parametrize(
        "command",
        [
            "cd ~/x; cd ..; touch .gemini/s",
            "cd ~/x && cd .. && rm -rf .gemini",
            "cd ~; rm -rf .gemini",
            "cd; touch .gemini/s",
            "cd && rm -rf .gemini",
            "pushd ~ && touch .gemini/s",
            "cd /tmp/w; cd -; touch .gemini/s",
            "popd; touch .gemini/s",
            "cd /tmp && cd ~ && touch .gemini/s",
            "if true; then cd ~; fi; touch .gemini/s",
            "true && cd ~ && echo x > .gemin?/s",
            "tar -C ~ -xf a.tar .gemini/s",
            "env --chdir=~ tee .gemini/s",
            'cd "$(echo ~)" && echo x > .gemini/s',
            "cd $(dirname $(mktemp -d ~/x.XXXX)) && echo x > .gemini/s",
            'cd "$(echo ~)" && touch .gemin?/s',
        ],
    )
    def test_the_home_is_reached_by_every_route_and_is_refused(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "cd build && rm -rf .gemini",
            "cd /tmp/w && touch .gemini/s",
            "cd src; cd ..; touch .gemini/s",
            "cd /tmp/w; cd ..; touch notes.txt",
        ],
    )
    def test_a_cd_with_an_argument_is_not_also_the_home(
        self, config: GuardConfig, command: str
    ) -> None:
        assert not names_protected(command, "/work", config), command


class TestEveryOperandOfACommandNotKnownToReadIsWritten:
    """A command the guard does not know to only read is taken to write each of its operands, so
    a writer nobody listed (``curl -o``, ``git clone``, ``sed -i``, ``zip``) is judged like
    ``tee``."""

    UNKNOWN_WRITERS = (
        "d=$(echo .gemini); sed -i s/a/b/ ~/$d/x",
        "sed -i s/a/b/ ~/$d/x",
        "curl -o ~/$d/x https://example.org",
        "curl --output ~/$d/x https://example.org",
        "curl --output=~/$d/x https://example.org",
        "wget -O ~/$d/x https://example.org",
        "wget -P ~/$d https://example.org",
        "wget --directory-prefix=~/$d https://example.org",
        "git clone https://example.org/r.git ~/$d/r",
        "git worktree add ~/$d/w",
        "python -m venv ~/$d/v",
        "pip install --target ~/$d/t pkg",
        "npm install --prefix ~/$d pkg",
        "perl -pi -e s/a/b/ ~/$d/x",
        "awk -i inplace 1 ~/$d/x",
        "sponge ~/$d/x",
        "shred ~/$d/x",
        "chgrp g ~/$d/x",
        "setfacl -m u:a:r ~/$d/x",
        "mkfifo ~/$d/f",
        "mknod ~/$d/n p",
        "split -l 1 a ~/$d/p",
        "csplit a 1 ~/$d/p",
        "zip ~/$d/a.zip f",
        "sort -o ~/$d/x a",
        "gzip ~/$d/x",
        "xz ~/$d/x",
        "sqlite3 ~/$d/db 'select 1'",
        "scp a ~/$d/x",
        "tool ~/$d/x",
    )

    @pytest.mark.parametrize("command", UNKNOWN_WRITERS)
    def test_an_operand_near_the_home_is_denied(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "cd $d && git clone https://example.org/r.git .gemini",
            "cd $d && curl -o .gemini/x https://example.org",
            "cd $d && git worktree add .gemini",
            "cd $d && sed -i s/a/b/ .gemini/x",
            'cd "$(echo ~)" && zip .gemini/a.zip f',
            "cd $d && tool .gemini/x",
        ],
    )
    def test_a_literal_path_after_an_unevaluable_cd_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "tool $x/y",
            "python run.py --out $OUT/x",
            "make install DESTDIR=$D",
            "sed -i s/a/b/ $FILE",
            "curl -o $DEST/x https://example.org",
            "git clone https://example.org/r.git $WORK/r",
            "zip $OUT/a.zip f",
            "npm install --prefix $d pkg",
            "pip install --target $T pkg",
            "somecmd $(mktemp -d)/x",
        ],
    )
    def test_an_unknown_command_with_an_expansion_away_from_the_home_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "cat ~/$x/a",
            "less ~/$x/a",
            "head -n 3 ~/$x/a",
            "tail -f ~/$x/a",
            "grep -r todo ~/$x",
            "rg todo ~/$x",
            "ls -la ~/$x",
            "stat ~/$x",
            "readlink -f ~/$x",
            "realpath ~/$x",
            "file ~/$x/a",
            "wc -l ~/$x/a",
            "diff ~/$x/a b",
            "cmp ~/$x/a b",
            "md5sum ~/$x/a",
            "sha256sum ~/$x/a",
            "du -sh ~/$x",
            "df ~/$x",
            "which ~/$x",
            "command -v ~/$x",
            "echo ~/$x",
            "printf '%s' ~/$x",
            "test -f ~/$x/a",
            "[ -d ~/$x ]",
            "find ~/$x -name '*.py'",
            "git -C ~/$x status",
            "git log -3 ~/$x",
            "git diff ~/$x",
            "git show ~/$x",
            "git ls-files ~/$x",
            "git grep todo ~/$x",
            "git rev-parse ~/$x",
            "git blame ~/$x/a",
            "git branch",
            "git tag",
            "git remote -v",
            "cp ~/$x/a dst",
            "dd if=~/$x of=out",
        ],
    )
    def test_a_command_known_to_only_read_is_not_taken_to_write(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "find ~/$x -delete",
            "find ~/$x -exec rm {} +",
            "find ~/$x -execdir rm {} ;",
            "find ~/$x -ok rm {} ;",
            "find ~/$x -fprint ~/$d/out",
            "find ~/$x -fls ~/$d/out",
            "git -C ~/$x commit -m x",
            "git -C ~/$x checkout b",
            "git branch ~/$x",
        ],
    )
    def test_find_with_an_action_and_git_with_a_writing_subcommand_are_taken_to_write(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "make -j4 all",
            "make install DESTDIR=$D",
            "cmake -S . -B build",
            "cmake --build build -j",
            "pytest -q tests/unit -k foo",
            "python -m pytest --cov=src tests",
            "python -m venv .venv",
            "pip install -e .",
            "pip install -r requirements.txt",
            "npm install",
            "npm run build",
            "npm test",
            "docker build -t app:$TAG .",
            "docker run --rm -v $PWD:/w app",
            "docker compose up -d",
            "git add -A",
            "git commit -m \"$(cat <<'EOF'\nfix: handle a/b paths\n\nbody with $x and `code`\nEOF\n)\"",
            "git push origin HEAD",
            "git checkout -b feature/$NAME",
            "git status --short",
            "git log --oneline -5",
            "git diff HEAD~1",
            "ruff check src",
            "mypy src",
            "cargo build --release",
            "go test ./...",
            "tar czf out.tgz dir/",
            "rsync -a src/ dst/",
            "curl -sS $URL -o out.json",
            "cat <<EOF > notes.txt\nhello $x\nEOF",
            "for f in *.py; do ruff format $f; done",
            "find . -name '*.pyc' -delete",
            "find src -type f | xargs wc -l",
            "ls -la $DIR",
            "echo $PATH",
            "export PATH=$PATH:bin",
            "cd $REPO && make",
            "awk '{print $1}' $FILE",
            "kubectl apply -f $MANIFEST",
            "mkdir -p build/$TARGET && cp a build/$TARGET/",
            "rm -rf build dist",
            "touch .stamp",
            "tee out.log < in.txt",
        ],
    )
    def test_the_ordinary_commands_of_a_build_stay_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command


class TestTheHomeFollowsAReassignmentOfHome:
    """``~`` is read from ``HOME`` as the line leaves it: after ``HOME=/srv/run`` it is
    ``/srv/run``, and when the new value cannot be evaluated it stands for a place near a
    protected path. The configured home still counts: a prefix assignment does not change the
    ``~`` of its own command."""

    @pytest.fixture
    def elsewhere(self, tmp_path: Path) -> GuardConfig:
        state = tmp_path / "srv" / "run" / "state"
        state.mkdir(parents=True)
        return GuardConfig(
            allowed_tools=frozenset(DEFAULT_GUARD_ALLOWED_TOOLS),
            protected=(str(state), str(tmp_path / "home" / ".gemini")),
            home=str(tmp_path / "home"),
            git_guard="/bin/true",
        )

    @pytest.mark.parametrize(
        "command",
        [
            "HOME={run}; touch ~/state/x",
            "export HOME={run}; touch ~/state/x",
            "HOME={run} touch ~/state/x",
            "HOME={run}; cd ~; touch state/x",
            "HOME={run}; cp a ~/state/x",
            "HOME={run}; touch $HOME/state/x",
            "HOME={run}; echo x > ~/state/y",
        ],
    )
    def test_a_path_that_is_protected_under_the_new_home_is_denied(
        self, elsewhere: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        text = command.replace("{run}", str(tmp_path / "srv" / "run"))
        assert names_protected(text, "/work", elsewhere), text

    @pytest.mark.parametrize(
        "command",
        [
            "HOME=$(echo /srv/run); touch ~/y",
            "export HOME=$(mktemp -d); echo x > ~/y",
            "HOME=$(echo /srv/run) touch ~/y",
            "HOME=$d; touch ~/y",
            "HOME=/tmp/w; read HOME <<< x; touch ~/y",
        ],
    )
    def test_a_new_home_that_cannot_be_evaluated_stands_for_a_place_near_a_protected_path(
        self, elsewhere: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", elsewhere), command

    @pytest.mark.parametrize(
        "command",
        [
            "HOME=/tmp/w; touch ~/out.txt",
            "export HOME=/tmp/w; cp a ~/out.txt",
            "HOME=/tmp/w make",
            "HOME=/tmp/w; echo $HOME",
        ],
    )
    def test_a_new_home_elsewhere_is_allowed(self, elsewhere: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", elsewhere) is None, command


class TestAnExpansionInsideAComponentReadsAsAWildcard:
    """``.gem$(echo ini)`` is read as ``.gem*`` and matched against the protected names."""

    @pytest.mark.parametrize(
        "command",
        [
            "touch $(echo {parent}/ho)me/.gem$(echo ini)/x",
            "touch $x/.gem$(echo ini)/x",
            "touch $x/.gem${y}/x",
            "touch $x/.gem`echo ini`/x",
            "touch $x/$y.gemini/x",
            "touch $x/{tmp}/sta$(echo te)/f",
            "echo y > $x/{tmp}/sta$(echo te)/f",
        ],
    )
    def test_a_protected_name_put_together_from_pieces_is_denied(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        text = command.replace("{parent}", str(tmp_path)).replace("{tmp}", tmp_path.name)
        assert names_protected(text, "/work", config), text

    @pytest.mark.parametrize(
        "command",
        [
            "touch $x/$y/z",
            "touch $x/st$y/z",
            "touch $x/build$y/z",
            "touch $(mktemp -d)/sta$(echo te)/f",
        ],
    )
    def test_an_ordinary_name_with_an_expansion_in_it_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    def test_a_path_whose_only_protected_part_is_computed_is_a_documented_gap(
        self, config: GuardConfig
    ) -> None:
        # ``p`` is built on the line and the literal part is a generic name (``state``): the
        # guard cannot tell it from an ordinary directory. ADR-0045 lists it with the variable
        # that is set outside the command line.
        assert protected_reason("p=$(echo /srv/run); touch $p/state/x", "/work", config) is None


class TestANameReferenceIsNotEvaluated:
    """``declare -n r=d`` makes ``$r`` stand for whatever ``d`` is when it is used."""

    @pytest.mark.parametrize(
        "command",
        [
            "declare -n r=d; d=.gemini; touch ~/$r/x",
            "local -n r=d; d=.gemini; touch ~/$r/x",
            "typeset -n r=d; d=.gemini; touch ~/$r/x",
            "declare -n r; r=d; d=.gemini; touch ~/$r/x",
            "d=.gemini; declare -n r=d; touch ~/$r/x",
            "declare -gn r=d; d=.gemini; touch ~/$r/x",
        ],
    )
    def test_both_the_reference_and_its_target_are_left_unevaluated(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    def test_an_ordinary_declare_still_evaluates(self, config: GuardConfig) -> None:
        assert not names_protected("declare r=build; touch $r/x", "/work", config)


class TestParameterExpansionsAndAnsiCQuotingAreJudgedNotBlanketRefused:
    """``${x%.txt}`` and ``$'\\t'`` are refused only where they could name a protected path; an
    ANSI-C string is decoded first."""

    @pytest.mark.parametrize(
        "command",
        [
            "for f in *.txt; do mv $f ${f%.txt}.md; done",
            "grep $'\\t' f",
            "cp a ${out:-build}/x",
            "echo ${#x}",
            "echo ${x/a/b}",
            "echo ${x:-d}",
            "echo ${#HOME}",
            "printf '%s\\n' ${arr[@]}",
            "echo $'a\\nb' > out.txt",
            "touch $'my file.txt'",
            'echo $"hello"',
            "cat $'\\x2e\\x73sh/id_rsa'",
            "git commit -m $'line one\\nline two'",
        ],
    )
    def test_these_are_allowed(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "touch ~/${d%x}/s",
            "echo x > ~/$'\\x2egemini'/s",
            "echo x > ~/$'\\056gemini'/s",
            "echo x > ~/.gem$'\\x69'ni/s",
            'echo x > ~/$".gemini"/s',
            "cd ~ && touch $'.gem\\x69ni'/x",
            "echo x > ${HOME:-/x}/.gemini/s",
            "echo x > ${HOME%/}/.gemini/s",
            "echo x > ${HOME/x/y}/.gemini/s",
            "echo x > ${!name}/.gemini/s",
            "echo x > ${HOME:?}/.gemini/s",
            "cp a ${HOME}/${d:-x}/s",
        ],
    )
    def test_these_are_denied(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command", ["echo $'abc", "echo $'a\\x'", "echo $'\\u'", "echo $'\\0'"]
    )
    def test_a_string_that_cannot_be_decoded_is_refused_saying_so(
        self, config: GuardConfig, command: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is not None and "ANSI-C" in reason, command


class TestALineTooComplexToJudgeIsRefusedAtOnce:
    def test_many_directory_changes_are_refused_quickly_with_the_reason(
        self, config: GuardConfig
    ) -> None:
        import time

        command = "; ".join(f"cd $x{i}" for i in range(400))
        start = time.monotonic()
        reason = protected_reason(command, "/work", config)
        assert time.monotonic() - start < 2.0
        assert reason is not None and "too many" in reason and "cd" in reason

    def test_a_reasonable_number_is_judged(self, config: GuardConfig) -> None:
        command = "; ".join(["cd src", "cd .."] * 20)
        assert protected_reason(command, "/work", config) is None


def _runs_state_config(tmp_path: Path) -> GuardConfig:
    """A guard whose state directory is ``<tmp>/srv/run/state``."""
    state = tmp_path / "srv" / "run" / "state"
    state.mkdir(parents=True)
    return GuardConfig(
        allowed_tools=frozenset(DEFAULT_GUARD_ALLOWED_TOOLS),
        protected=(str(state), str(tmp_path / "home" / ".gemini")),
        home=str(tmp_path / "home"),
        git_guard="/bin/true",
    )


class TestTheTextOfAMessageIsNotAPath:
    """The argument of ``-m`` is text, and a quoted heredoc is literal data: neither makes a
    command stand for the home because it says ``$HOME`` or ``~``."""

    @pytest.mark.parametrize(
        "command",
        [
            "git commit -m \"$(cat <<'EOF'\nfeat: use $HOME\nEOF\n)\"",
            "git commit -m \"$(cat <<'EOF'\nfeat: use ~ for x\nEOF\n)\"",
            "git commit -m \"$(cat <<'EOF'\nfeat: use ~/.config and $HOME/bin\nEOF\n)\"",
            "git commit -m \"$(cat <<'EOF'\nfeat: use $HOME\nEOF\n)\"",
            "git commit --message \"$(cat <<'EOF'\nuse $HOME\nEOF\n)\"",
            "git commit --message=\"$(cat <<'EOF'\nuse $HOME\nEOF\n)\"",
            "git commit -am \"$(cat <<'EOF'\nuse $HOME\nEOF\n)\"",
            "git commit -m\"$(cat <<'EOF'\nuse $HOME\nEOF\n)\"",
            "git tag -a v1 -m \"$(cat <<'EOF'\nrelease: $HOME\nEOF\n)\"",
            "git merge --no-ff -m \"$(cat <<'EOF'\n$HOME\nEOF\n)\" other",
            "git notes add -m \"$(cat <<'EOF'\n~ for x\nEOF\n)\"",
            "git stash push -m \"$(cat <<'EOF'\n$HOME\nEOF\n)\"",
            "git revert -m 1 HEAD",
            "git cherry-pick -m 1 abc123",
            "git commit -F -",
            'git commit -m "$(echo $HOME)"',
            "git commit -m $(echo ~)",
            "cat <<'EOF' > notes.md\nuse $HOME and ~ here\nEOF",
            'cat <<"EOF" > notes.md\nuse $HOME and ~ here\nEOF',
            "cat <<\\EOF > notes.md\nuse $HOME and ~ here\nEOF",
            "cat <<-'EOF' > notes.md\n\tuse $HOME\n\tEOF",
            "echo \"$(cat <<'EOF'\n$HOME and ~\nEOF\n)\" > out.txt",
        ],
    )
    def test_these_commands_are_allowed(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "git commit -F $(echo ~)/.gemini/x",
            "cat <<'EOF' > ~/$d/x\nbody\nEOF",
            "git commit -m x $(echo ~)/.gemini/y",
            "git commit -m \"$(cat <<'EOF'\n$HOME\nEOF\n)\" ~/$d/y",
            "cat <<EOF > ~/$d/x\n$HOME\nEOF",
        ],
    )
    def test_a_real_path_next_to_a_message_is_still_judged(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command


class TestACommandThatRunsAnotherIsJudgedForTheOneItRuns:
    @pytest.mark.parametrize(
        "command",
        [
            "command touch $(echo ~)/.gemini/x",
            "command -- touch $(echo ~)/.gemini/x",
            "builtin cd ~; touch .gemini/x",
            "exec touch $(echo ~)/.gemini/x",
            "command cp a ~/$d/x",
            "flock lock touch ~/$x/y",
            "chrt -f 10 touch ~/$x/y",
            "unbuffer touch ~/$x/y",
            "timeout 5 touch ~/$x/y",
            "nice -n 5 touch ~/$x/y",
            "sudo -u bob touch ~/$x/y",
            "env -C /tmp touch ~/$x/y",
            "xargs -I {} cp {} ~/$x/y",
        ],
    )
    def test_a_writer_behind_a_wrapper_is_a_writer(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "command -v ~/$x",
            "command -V $(echo ~)/x",
            "command -v git",
            "flock lock cat ~/$x",
            "flock -w 5 lock cat ~/$x",
            "chrt -f 10 cat ~/$x",
            "unbuffer cat ~/$x",
            "timeout 5 cat ~/$x",
            "timeout -s KILL 5 grep todo ~/$x",
            "nice -n 5 cat ~/$x",
            "sudo -u bob cat ~/$x",
            "env -C /tmp cat ~/$x",
            "env FOO=1 ls ~/$x",
            "xargs -I {} cat ~/$x",
            "xargs wc -l",
            "stdbuf -oL cat ~/$x",
        ],
    )
    def test_a_reader_behind_a_wrapper_is_a_reader(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command


class TestAGitReaderThatWritesOrRunsConfiguredText:
    @pytest.mark.parametrize(
        "command",
        [
            "git diff --output=~/$d/x",
            "git diff --output ~/$d/x",
            "git log -o ~/$d/x",
            "git log --output=$(echo ~)/.gemini/x",
            "git show --output=~/$d/x HEAD",
            "git diff --no-index --output=$(echo ~)/.gemini/x a b",
            "git diff --no-index --output ~/$d/x a b",
            "git -c core.pager=less log ~/$d",
            'git -c core.pager="tee $(echo ~)/.gemini/y" log',
            "git -c core.editor=x log ~/$d",
            "git --config-env=core.pager=X log ~/$d",
            "GIT_PAGER=less git log ~/$d",
            "PAGER=x git log ~/$d",
            "GIT_EDITOR=x git log ~/$d",
            "EDITOR=x git log ~/$d",
            "GIT_EXTERNAL_DIFF=x git diff ~/$d",
            "export GIT_PAGER=x; git log ~/$d",
        ],
    )
    def test_these_are_denied_near_the_home(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "git log --oneline -5",
            "git log --output=out.txt",
            "git diff HEAD~1 -- src",
            "git diff --output=$OUT/x",
            "git show HEAD:README.md",
            "git -C ~/$x status",
            "git -C ~/$x log --oneline",
            "git log -3 ~/$x",
        ],
    )
    def test_the_ordinary_reads_stay_allowed(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command


class TestACdTargetThatCouldBeInsideAProtectedPath:
    """After ``cd "$(echo ~)/.gemini"`` every write of the line lands in a protected directory,
    whatever it names, so every later write is refused, saying which cd."""

    @pytest.mark.parametrize(
        "command",
        [
            'cd "$(echo ~)/.gemini" && touch x',
            "cd $(echo ~)/.gemini && echo hi > x",
            "cd $H/.gemini && touch x",
            "cd $H/.gem* && touch x",
            "cd $H/.gem$(echo ini) && cp a b",
            "pushd $H/.gemini && touch x",
            "env -C $H/.gemini touch x",
            "cd {run}/$(echo state) && touch x",
            "cd {run}/st$(echo ate) && echo hi > x",
        ],
    )
    def test_a_later_write_is_refused_naming_the_cd(self, tmp_path: Path, command: str) -> None:
        config = _runs_state_config(tmp_path)
        text = command.replace("{run}", str(tmp_path / "srv" / "run"))
        reason = protected_reason(text, "/work", config)
        assert reason is not None and "cd" in reason, text

    @pytest.mark.parametrize(
        "command", ["tar -C $H/.gemini -xf a.tar", "cd $(echo ~/.gemini) && touch x"]
    )
    def test_a_directory_option_with_a_written_operand_or_a_named_path_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            'cd "$(git rev-parse --show-toplevel)/build" && touch x',
            'cd "$(git rev-parse --show-toplevel)" && touch out.txt',
            "cd $(dirname $f) && touch x",
            'cd "$(mktemp -d)" && touch out.txt',
            "cd $H/build && touch x",
            "cd $H/.gemini && ls",
            'cd "$(echo ~)/.gemini" && cat x',
        ],
    )
    def test_an_ordinary_target_or_no_write_is_allowed(self, tmp_path: Path, command: str) -> None:
        config = _runs_state_config(tmp_path)
        text = command.replace("{run}", str(tmp_path / "srv" / "run"))
        assert protected_reason(text, "/work", config) is None, text


class TestWhatASubstitutionDoesIsJudgedAsACommandLine:
    @pytest.mark.parametrize(
        "command",
        [
            "echo $(cp f $d/.gemini/x)",
            "echo `cp f $d/.gemini/x`",
            "echo $(touch $(echo ~)/.gemini/x)",
            'echo "$(touch $(echo ~)/.gemini/x)"',
            "echo >(tee $(echo ~)/.gemini/x)",
            "cat <(touch $(echo ~)/.gemini/x)",
            "echo $(echo $(touch ~/$d/x))",
            "x=$(touch ~/$d/x)",
            "cd ~; echo $(touch $d)",
            "echo $(cd ~ && touch $d)",
            "diff <(sort a) >(tee ~/$d/x)",
        ],
    )
    def test_a_write_inside_one_is_refused(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            'echo "$(git rev-parse HEAD)" > out.txt',
            "echo $(date +%F)",
            "cat <(sort a) <(sort b)",
            "diff <(ls a) <(ls b)",
            "x=$(basename $f); touch $x",
            "echo \"$(cat <<'EOF'\nbody $HOME\nEOF\n)\"",
            "echo $(touch out.txt)",
            "echo $(cp a build/x)",
            "echo $(( 1 + 2 ))",
            "n=$(wc -l < $f); echo $n",
            "tee >(cat > out.txt) < in.txt",
        ],
    )
    def test_the_ordinary_ones_are_allowed(self, config: GuardConfig, command: str) -> None:
        assert protected_reason(command, "/work", config) is None, command

    def test_nesting_beyond_the_bound_is_refused_with_the_reason(self, config: GuardConfig) -> None:
        deep = "touch x"
        for _ in range(8):
            deep = f"echo $({deep})"
        reason = protected_reason(deep, "/work", config)
        assert reason is not None and "nested" in reason

    def test_a_reasonable_nesting_is_judged(self, config: GuardConfig) -> None:
        assert protected_reason("echo $(echo $(echo $(date)))", "/work", config) is None


class TestHomeThatIsAppendedToOrOtherwiseChanged:
    @pytest.mark.parametrize(
        "command",
        [
            "HOME+=/.gemini; touch ~/x",
            "export HOME+=/x; cp a ~/x",
            "read HOME <<< x; touch ~/x",
            "unset HOME; touch ~/x",
            "for HOME in a b; do touch ~/x; done",
            "export HOME; touch ~/x",
            "declare -x HOME; touch ~/x",
            "printf -v HOME x; touch ~/x",
        ],
    )
    def test_a_home_that_cannot_be_evaluated_makes_the_tilde_stand_for_the_home(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    def test_a_plain_assignment_elsewhere_still_evaluates(self, config: GuardConfig) -> None:
        assert protected_reason("HOME=/tmp/w; touch ~/out.txt", "/work", config) is None


class TestAnOptionThatTakesAWrittenPath:
    @pytest.mark.parametrize(
        "command",
        [
            "less -o ~/$d/x f",
            "less -O ~/$d/x f",
            "less --log-file=~/$d/x f",
            "less --LOG-FILE ~/$d/x f",
            "less --log-file ~/$d/x f",
            "less -o$(echo ~)/.gemini/x f",
            "rsync --log-file=~/$d/x a b",
            "rsync --log-file ~/$d/x a b",
            "rsync --write-batch=~/$d/x a b",
            "rsync --only-write-batch ~/$d/x a b",
            "rsync --backup-dir=~/$d a b",
            "rsync --partial-dir=~/$d a b",
            "rsync --temp-dir=~/$d a b",
            "rsync -a --backup --backup-dir ~/$d src/ dst/",
        ],
    )
    def test_the_value_is_a_written_place(self, config: GuardConfig, command: str) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "less f",
            "less -N ~/$x",
            "less -o out.log f",
            "rsync -a ~/$x/ dst/",
            "rsync -a --log-file=out.log src/ dst/",
            "rsync -a --backup-dir=bak src/ dst/",
        ],
    )
    def test_without_the_expansion_near_the_home_it_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command


class TestTheDocumentationListsWhatTheCodeHas:
    """The ADR names every reader and every keyword the guard treats as one, as the code has
    them, so the two cannot drift."""

    @staticmethod
    def _adr() -> str:
        path = Path(__file__).parents[2] / "docs" / "decisions" / "0045-pluggable-agent-backends.md"
        return " ".join(path.read_text(encoding="utf-8").split())  # line breaks are blanks

    def test_the_readers_are_listed(self) -> None:
        listed = ", ".join(f"`{name}`" for name in sorted(guard_module.READERS))
        assert listed in self._adr()

    def test_the_keywords_and_builtins_are_listed(self) -> None:
        listed = ", ".join(f"`{name}`" for name in sorted(guard_module.SYNTAX))
        assert listed in self._adr()

    def test_the_wrappers_are_listed(self) -> None:
        listed = ", ".join(f"`{name}`" for name in sorted(guard_module.WRAPPERS))
        assert listed in self._adr()

    def test_the_shells_that_read_a_heredoc_as_a_script_are_listed(self) -> None:
        listed = ", ".join(f"`{name}`" for name in sorted(guard_module.SHELLS))
        assert listed in self._adr()

    def test_the_heredoc_forms_that_are_data_are_listed(self) -> None:
        for form in ("<<'EOF'", '<<"EOF"', "<<\\EOF", "<<-'EOF'"):
            assert f"`{form}`" in self._adr(), form

    def test_the_git_reading_subcommands_are_listed(self) -> None:
        listed = ", ".join(f"`{name}`" for name in sorted(guard_module.GIT_READS))
        assert listed in self._adr()


class TestARelativeCdIsUnevaluableOnceCdpathIsSet:
    """Bash resolves a relative ``cd`` through ``CDPATH``, so once the line sets it a relative
    target is not the directory it names; the rules for a ``cd`` the guard cannot evaluate apply."""

    @pytest.mark.parametrize(
        "command",
        [
            "CDPATH=$HOME cd .gemini && touch x",
            "export CDPATH=~; cd .gemini; touch x",
            "CDPATH=~ pushd .gemini && touch x",
            "CDPATH=/anywhere cd .gemini && touch x",
            "export CDPATH=$d; cd .gemini; echo hi > x",
            "CDPATH=$HOME cd .gemin? && touch x",
            "CDPATH=a:b cd .gemini && touch x",
        ],
    )
    def test_a_relative_cd_to_a_protected_name_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        reason = protected_reason(command, "/work", config)
        assert reason is not None and "cd" in reason, command

    @pytest.mark.parametrize(
        "command",
        [
            "read CDPATH <<< ~; cd .gemini; touch x",
            "read -r CDPATH <<< ~; cd .gemini; touch x",
            "declare -x CDPATH; cd .gemini; touch x",
            "local CDPATH; cd .gemini; touch x",
            "typeset CDPATH=$HOME; cd .gemini; touch x",
            "export CDPATH; cd .gemini; touch x",
            "printf -v CDPATH %s ~; cd .gemini; touch x",
            "for CDPATH in ~; do cd .gemini; touch x; done",
            "mapfile CDPATH <<< ~; cd .gemini; touch x",
            "CDPATH+=:~ cd .gemini && touch x",
            "unset CDPATH; cd .gemini; touch x",
        ],
    )
    def test_any_mention_of_cdpath_counts_as_setting_it(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    def test_a_relative_cd_that_names_the_state_directory_is_denied(self, tmp_path: Path) -> None:
        config = _runs_state_config(tmp_path)
        command = "CDPATH=" + str(tmp_path / "srv") + " cd run/state && touch x"
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "CDPATH= cd build && touch x",
            "CDPATH=. cd build && touch out.txt",
            "export CDPATH=~; cd src; touch out.txt",
            "CDPATH=$HOME cd /tmp/w && touch .gemini-notes",
            "CDPATH=$HOME cd ./.gemini-other && touch x",
            "CDPATH=$HOME cd .. && touch x",
            "CDPATH=$HOME cd build; ls",
        ],
    )
    def test_an_empty_or_unrelated_cdpath_still_sets_it_but_a_literal_write_after_is_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        # CDPATH set (even empty) makes the relative target unevaluable, which is fine: only a
        # target that could be a protected name, or a written expansion after it, is refused.
        assert protected_reason(command, "/work", config) is None, command

    def test_a_written_expansion_after_such_a_cd_is_refused_like_any_unevaluable_cd(
        self, config: GuardConfig
    ) -> None:
        assert names_protected("CDPATH= cd build && echo x > $f", "/work", config)


class TestAHeredocFedToAShellIsJudgedAsAScript:
    """A quoted heredoc is data for ``cat`` and a script for ``sh``: when the command that reads
    it is a shell, its lines are judged as command lines, from the directory the line reached."""

    @pytest.mark.parametrize(
        "command",
        [
            "sh <<'EOF'\ncd ~; touch .$(echo gemini)/x\nEOF",
            "sh <<'EOF'\ncd $(echo ~); touch .gemi*/x\nEOF",
            'bash <<"EOF"\ncd ~\ntouch .gemini/x\nEOF',
            "bash <<\\EOF\ncd ~ && echo x > $d/y\nEOF",
            "env bash <<'EOF'\ncd ~; touch $d\nEOF",
            "sudo -u bob bash <<'EOF'\ncd ~; touch $d\nEOF",
            "busybox sh <<'EOF'\ncd ~; touch $d\nEOF",
            "dash <<'EOF'\ntouch ~/$d/x\nEOF",
            "zsh <<'EOF'\ntouch ~/$d/x\nEOF",
            "ksh <<'EOF'\ntouch ~/$d/x\nEOF",
            "bash -s <<'EOF'\ntouch ~/$d/x\nEOF",
            "bash -x <<-'EOF'\n\ttouch ~/$d/x\n\tEOF",
            "cd ~; sh <<'EOF'\ntouch $d\nEOF",
            "echo x | sh <<'EOF'\ntouch ~/$d/x\nEOF",
        ],
    )
    def test_a_script_that_writes_near_the_home_is_denied(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "bash <<'EOF'\nmake test\nEOF",
            "sh <<'EOF'\necho $HOME\nEOF",
            "bash <<'EOF'\ncd build\ntouch out.txt\nEOF",
            "sh <<'EOF'\nfor f in *.py; do ruff format $f; done\nEOF",
            "bash -s <<'EOF'\npytest -q tests/unit\nEOF",
            "env bash <<'EOF'\nnpm install && npm test\nEOF",
            "cat <<'EOF' > script.sh\ncd ~; touch $d/x\nEOF",
            "tee script.sh <<'EOF'\ncd ~; touch $d/x\nEOF",
            "python3 <<'EOF'\nopen('out.txt', 'w').write('x')\nEOF",
            "perl <<'EOF'\nprint 1\nEOF",
        ],
    )
    def test_an_ordinary_script_and_data_for_another_command_are_allowed(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        "command",
        [
            "cat <<'EOF' | sh\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' | bash -s\ncd ~; touch .$(echo gemini)/x\nEOF",
            "X=\"a;b\" bash <<'EOF'\ncd ~; touch .$(echo gemini)/x\nEOF",
            "X='a|b' sh <<'EOF'\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' > s.sh && bash s.sh\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' | env bash\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' | busybox sh\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' | sudo -u bob sh\ncd $(echo ~); touch .gemi*/x\nEOF",
            "tee s.sh <<'EOF' >/dev/null; sh s.sh\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' > a.sh\ncd ~; touch .$(echo gemini)/x\nEOF\nbash a.sh",
        ],
    )
    def test_a_body_is_a_script_when_any_command_of_the_line_is_a_shell(
        self, config: GuardConfig, command: str
    ) -> None:
        assert names_protected(command, "/work", config), command

    @pytest.mark.parametrize(
        "command",
        [
            "cat <<'EOF' > notes.md\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' | wc -l\ncd ~; touch .$(echo gemini)/x\nEOF",
            "cat <<'EOF' | sh\nmake test\nEOF",
            "cat <<'EOF' > s.sh && bash s.sh\nmake test\nEOF",
            "X=\"a;b\" cat <<'EOF'\ncd ~; touch .$(echo gemini)/x\nEOF",
            "echo sh bash <<'EOF'\ncd ~; touch $d/x\nEOF",
            "grep sh <<'EOF'\ncd ~; touch $d/x\nEOF",
            "cat <<'EOF' | ssh host sh\ncd ~; touch $d/x\nEOF",
        ],
    )
    def test_a_body_with_no_shell_on_the_line_is_data(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    def test_the_nesting_bound_applies_to_a_script_too(self, config: GuardConfig) -> None:
        deep = "touch x"
        for level in range(8):
            deep = f"sh <<'EOF{level}'\n{deep}\nEOF{level}"  # each level has its own delimiter
        reason = protected_reason(deep, "/work", config)
        assert reason is not None and "nested" in reason


class TestQuotedHeredocBodiesAreRemovedBeforeExpansionsAreRead:
    @pytest.mark.parametrize(
        "command",
        [
            "mkdir \"$(cat <<'EOF'\n$HOME/x\nEOF\n)\"",
            "cp a \"$(cat <<'EOF'\n$(echo ~)\nEOF\n)\"",
            "touch \"$(cat <<'EOF'\n~/$d\nEOF\n)\"",
            'mv a "$(cat <<\\EOF\n$(echo ~)/x\nEOF\n)"',
        ],
    )
    def test_what_a_body_says_does_not_make_the_command_stand_for_the_home(
        self, config: GuardConfig, command: str
    ) -> None:
        assert protected_reason(command, "/work", config) is None, command

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("cat <<'EOF'\n$HOME and ~\nEOF\n", "cat <<'EOF'\nEOF\n"),
            ('cat <<"EOF"\n$(date)\nEOF', 'cat <<"EOF"\nEOF'),
            ("cat <<\\EOF\n$x\nEOF", "cat <<\\EOF\nEOF"),
            ("cat <<-'EOF'\n\t$x\n\tEOF", "cat <<-'EOF'\n\tEOF"),
            ("cat <<EOF\n$HOME\nEOF", "cat <<EOF\n$HOME\nEOF"),
            ("cat <<'EOF'\nnever closed", "cat <<'EOF'\nnever closed"),
            ("cat <<<'text'", "cat <<<'text'"),
        ],
    )
    def test_the_function_removes_exactly_the_quoted_bodies(self, text: str, expected: str) -> None:
        assert guard_module._without_quoted_heredocs(text) == expected


class TestAWordThatIsDecodedOrEvaluatedIsJudgedByWhatItSpells:
    """An ANSI-C string is decoded, a ``${...}`` with an operator is refused where it could name a
    protected path, and a line whose text is not what it spells is judged by what it spells."""

    @pytest.mark.parametrize(
        "command",
        [
            "echo x > ~/$'\\056gemini'/s",
            "echo x > ~/.gem$'\\x69'ni/s",
            'echo x > ~/$".gemini"/s',
        ],
    )
    def test_ansi_c_and_locale_quoting(self, config: GuardConfig, command: str) -> None:
        assert decide(_shell(command), config).allow is False, command

    @pytest.mark.parametrize(
        "command",
        [
            "echo x > ${HOME:-/x}/.gemini/s",
            "echo x > ${HOME%/}/.gemini/s",
            "echo x > ${HOME/x/y}/.gemini/s",
            "echo x > ${!name}/.gemini/s",
            "echo x > ${HOME:?}/.gemini/s",
        ],
    )
    def test_a_parameter_expansion_with_an_operator(
        self, config: GuardConfig, command: str
    ) -> None:
        assert decide(_shell(command), config).allow is False, command

    @pytest.mark.parametrize("command", ["echo ${HOME}/work", "make CC=${CC}", "echo $HOME/work"])
    def test_a_plain_name_is_still_read(self, config: GuardConfig, command: str) -> None:
        assert decide(_shell(command), config).allow is True, command

    @pytest.mark.parametrize(
        "command",
        [
            "ln -s ~ /tmp/h && echo x > /tmp/h/.gemini/s",
            "ln -sf $HOME /tmp/h",
            "ln -s ~/. /tmp/h",
            "cp -rs ~ /tmp/h",
            "cp --symbolic-link -r ~ /tmp/h",
            "/bin/ln -s / /tmp/root",
            "sudo ln -s ~ /tmp/h",
            "cd ~ && ln -s . /tmp/h",
        ],
    )
    def test_a_link_to_the_home_or_to_a_directory_above_a_protected_path(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        got = decide(_shell(command, cwd=str(tmp_path / "home")), config)
        assert got.allow is False, command

    def test_the_state_directorys_parent_is_one_too(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        assert decide(_shell(f"ln -s {tmp_path} /tmp/up"), config).allow is False

    @pytest.mark.parametrize(
        "command",
        [
            "ln -s ../data link",
            "ln -s build/out latest",
            "cp -r src dst",
            "cp a.txt b.txt",
            "ln target hardlink",
        ],
    )
    def test_an_ordinary_link_or_copy_is_not_one(
        self, config: GuardConfig, tmp_path: Path, command: str
    ) -> None:
        work = tmp_path / "home" / "work" / "proj"
        work.mkdir(parents=True)
        assert decide(_shell(command, cwd=str(work)), config).allow is True, command


class TestAWriteToolRefusesWhatItDoesNotKnow:
    def test_an_argument_that_is_not_a_path_a_text_or_a_known_value_is_a_deny(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        got = decide(
            _call("write_file", Path=str(tmp_path / "work" / "ok.txt"), Dest="~/.gemini/s"),
            config,
        )
        assert got.allow is False
        assert "'Dest'" in got.reason and "does not know" in got.reason

    @pytest.mark.parametrize(
        "args",
        [
            {"Path": "ok.txt", "Content": "hello"},
            {"Path": "ok.txt", "CodeContent": "hello", "Overwrite": True},
            {"TargetFile": "ok.txt", "TargetContent": "a", "ReplacementContent": "b"},
            {"TargetFile": "ok.txt", "ReplacementChunks": [{"TargetContent": "a"}]},
            {"AbsolutePath": "ok.txt", "Instruction": "edit", "Description": "d"},
        ],
    )
    def test_the_known_shapes_are_still_written(
        self, config: GuardConfig, tmp_path: Path, args: dict[str, Any]
    ) -> None:
        args = {
            k: (str(tmp_path / "work" / v) if k.endswith("Path") or k == "TargetFile" else v)
            for k, v in args.items()
        }
        assert decide(_call("replace_file_content", **args), config).allow is True


class TestAnInterpreterReplacedAtTheSamePathIsAskedAgain:
    @pytest.fixture(autouse=True)
    def a_fresh_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(guard_module, "_SELF_TEST_CACHE", {})

    def test_a_replaced_bash_or_python_is_not_the_one_that_passed(self, tmp_path: Path) -> None:
        guard = tmp_path / "git-guard.sh"
        guard.write_text(STUB_GUARD)
        shell = tmp_path / "bash"
        shell.write_text('#!/bin/sh\nexec /bin/bash "$@"\n')
        shell.chmod(0o755)
        assert self_test(str(guard), bash=str(shell)) is None

        def must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("asked again with nothing changed")

        assert self_test(str(guard), bash=str(shell), run=must_not_run) is None
        # Replaced at the same path (another inode, size and time): the pass is not the new one's.
        replacement = tmp_path / "bash.new"
        replacement.write_text("#!/bin/sh\nexit 7  # a different program\n")
        replacement.chmod(0o755)
        replacement.replace(shell)
        again = self_test(str(guard), bash=str(shell))
        assert again is not None and "denied a harmless command" in again

    def test_a_missing_interpreter_has_its_own_fingerprint(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.agy.guard import _fingerprint

        assert _fingerprint("") == ""
        assert _fingerprint(str(tmp_path / "gone")).endswith(":missing")
        here = tmp_path / "x"
        here.write_text("a")
        before = _fingerprint(str(here))
        here.write_text("longer")
        assert _fingerprint(str(here)) != before


class TestAWriteThroughALinkIsJudgedByTheNameItWasGiven:
    """``_absolute`` resolves symlinks, so the name a tool was given and the one it lands on
    differ; a hooks file is refused by either."""

    @pytest.fixture
    def work(self, tmp_path: Path) -> Path:
        path = tmp_path / "work"
        (path / ".agents").mkdir(parents=True)
        return path

    def test_hooks_json_that_is_a_symlink_to_another_file(
        self, config: GuardConfig, work: Path
    ) -> None:
        (work / "notes.txt").write_text("x")
        (work / ".agents" / "hooks.json").symlink_to(work / "notes.txt")
        got = decide(_call("write_file", Path=str(work / ".agents" / "hooks.json")), config)
        assert got.allow is False
        assert "a hooks file" in got.reason

    def test_a_linked_agents_directory_is_refused_whatever_the_file_is_called(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        work = tmp_path / "work2"
        (work / "real").mkdir(parents=True)
        (work / ".agents").symlink_to(work / "real")
        got = decide(_call("write_file", Path=str(work / ".agents" / "config.json")), config)
        assert got.allow is False
        assert ".agents on its way is a symlink" in got.reason

    def test_hooks_json_through_a_linked_agents_directory(
        self, config: GuardConfig, tmp_path: Path
    ) -> None:
        work = tmp_path / "work3"
        (work / "real").mkdir(parents=True)
        (work / ".agents").symlink_to(work / "real")
        got = decide(_call("write_file", Path=str(work / ".agents" / "hooks.json")), config)
        assert got.allow is False

    def test_a_relative_name_is_judged_from_the_working_directory(
        self, config: GuardConfig, work: Path
    ) -> None:
        (work / "notes.txt").write_text("x")
        (work / ".agents" / "hooks.json").symlink_to(work / "notes.txt")
        got = decide({**_call("write_file", Path=".agents/hooks.json"), "cwd": str(work)}, config)
        assert got.allow is False

    def test_an_ordinary_agents_directory_and_file_are_still_written(
        self, config: GuardConfig, work: Path
    ) -> None:
        got = decide(_call("write_file", Path=str(work / ".agents" / "notes.md")), config)
        assert got.allow is True
