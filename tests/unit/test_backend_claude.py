"""The ``claude`` backend does what the code it replaced did (ADR-0045).

``_old_build_argv`` below is ``runner.dispatcher.build_argv`` as it stood before
the interface existed, copied literally. It is the oracle for the new backend's
argv: a change to the flags, their order or the allow rules fails here, whoever
makes it.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from claude_task_runner.backends.base import (
    BackendUnavailable,
    ModelResolution,
    RefusalCode,
    SpawnRequest,
)
from claude_task_runner.backends.claude import ClaudeBackend
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.schema import Task
from claude_task_runner.runner.effort_levels import UnknownEffortLevel, validate_effort
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan
from claude_task_runner.runner.stream import StreamSummary, parse_lines

_OLD_ALLOW = ("Bash(git *)", "Bash(Rscript *)", "Bash(R *)", "Bash(make *)")


def _old_build_argv(
    task: Task,
    plan: SpawnPlan,
    *,
    claude_executable: str = "claude",
    add_dirs: list[Path] | None = None,
) -> list[str]:
    argv: list[str] = [
        claude_executable,
        "--print",
        "--output-format=stream-json",
        "--verbose",
        "--permission-mode",
        "acceptEdits",
        "--settings",
        json.dumps({"permissions": {"allow": list(_OLD_ALLOW)}}, separators=(",", ":")),
    ]
    if task.model:
        argv.extend(["--model", task.model])
    argv.extend(["--effort", task.effort])
    if task.allowed_tools:
        argv.extend(["--allowedTools", ",".join(task.allowed_tools)])
    for extra_dir in add_dirs or []:
        argv.extend(["--add-dir", str(extra_dir)])
    if plan.strategy is ResumeStrategy.RESUME and plan.session_id:
        argv.extend(["--resume", plan.session_id])
    argv.extend(plan.extra_args)
    argv.append("--")
    argv.append(plan.prompt)
    return argv


def _plans(prompt: str) -> list[SpawnPlan]:
    return [
        SpawnPlan(ResumeStrategy.FRESH, None, prompt, []),
        SpawnPlan(ResumeStrategy.FRESH, None, prompt, ["--debug", "--foo=bar"]),
        SpawnPlan(ResumeStrategy.RESUME, "sess-123", "Continue where you left off.", []),
        SpawnPlan(ResumeStrategy.RESUME, "sess-123", "Continue where you left off.", ["--debug"]),
        # a RESUME with no session id resumes nothing
        SpawnPlan(ResumeStrategy.RESUME, None, prompt, []),
    ]


_MATRIX = list(
    itertools.product(
        ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5", "some-future-model"],
        ["low", "medium", "high", "xhigh", "max"],
        [[], ["Read"], ["Read", "Write", "Bash(git *)"]],
        [[], [Path("/q")], [Path("/q"), Path("/data/a b"), Path("~/x")]],
        ["Do the thing", "--looks like a flag", "multi\nline\n  prompt with 'quotes' and \"more\""],
    )
)


@pytest.mark.parametrize(
    "executable", ["claude", "/opt/claude-2.1/bin/claude", "tests/shim/claude"]
)
def test_the_argv_is_byte_for_byte_what_it_was(executable: str) -> None:
    backend = ClaudeBackend()
    checked = 0
    for model, effort, tools, add_dirs, prompt in _MATRIX:
        task = Task(
            id="t", title="t", prompt=prompt, model=model, effort=effort, allowed_tools=tools
        )
        for plan in _plans(prompt):
            want = _old_build_argv(
                task, plan, claude_executable=executable, add_dirs=list(add_dirs)
            )
            got = backend.build_argv(
                SpawnRequest(
                    task=task,
                    plan=plan,
                    executable=executable,
                    add_dirs=list(add_dirs),
                    model=task.model,
                    effort=task.effort,
                    config_dir="/home/u/.claude_personal",
                )
            )
            assert got == want
            checked += 1
    assert checked == len(_MATRIX) * 5


def test_the_oracle_pins_the_flags_themselves() -> None:
    # A known answer, so the oracle cannot drift together with the backend.
    task = Task(id="t", title="t", prompt="P", model="claude-opus-5-5", effort="high")
    plan = SpawnPlan(ResumeStrategy.RESUME, "s1", "Continue where you left off.", ["--debug"])
    assert _old_build_argv(task, plan, add_dirs=[Path("/q")]) == [
        "claude",
        "--print",
        "--output-format=stream-json",
        "--verbose",
        "--permission-mode",
        "acceptEdits",
        "--settings",
        '{"permissions":{"allow":["Bash(git *)","Bash(Rscript *)","Bash(R *)","Bash(make *)"]}}',
        "--model",
        "claude-opus-5-5",
        "--effort",
        "high",
        "--add-dir",
        "/q",
        "--resume",
        "s1",
        "--debug",
        "--",
        "Continue where you left off.",
    ]


class TestAccountEnv:
    def test_the_default_account_adds_nothing(self) -> None:
        assert ClaudeBackend().account_env("") == {}

    def test_a_config_dir_is_exported(self, tmp_path: Path) -> None:
        assert ClaudeBackend().account_env(str(tmp_path)) == {"CLAUDE_CONFIG_DIR": str(tmp_path)}

    def test_a_long_lived_token_follows_it_in_that_order(self, tmp_path: Path) -> None:
        (tmp_path / "oauth-token").write_text("sk-ant-oat01-secret\n")
        env = ClaudeBackend().account_env(str(tmp_path))
        assert list(env) == ["CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"]
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-secret"

    def test_a_directory_that_does_not_exist_cannot_start_a_worker(self, tmp_path: Path) -> None:
        with pytest.raises(BackendUnavailable, match=r"CLAUDE_CONFIG_DIR does not exist"):
            ClaudeBackend().account_env(str(tmp_path / "nope"))

    def test_a_directory_that_cannot_be_expanded_cannot_start_a_worker(self) -> None:
        with pytest.raises(BackendUnavailable, match=r"cannot be expanded"):
            ClaudeBackend().account_env("~no-such-user-zz9/.claude")


def _settings() -> Settings:
    return Settings.model_validate(load_defaults())


class TestResolveModel:
    def test_a_configured_pair_is_served_as_written(self) -> None:
        got = ClaudeBackend().resolve_model("claude-opus-5-5", "high", _settings())
        assert got == ModelResolution(model="claude-opus-5-5", effort="high")

    def test_an_unknown_model_is_refused_with_the_old_message(self) -> None:
        refusal = ClaudeBackend().resolve_model("no-such-model", "high", _settings())
        assert not isinstance(refusal, ModelResolution)
        assert refusal.code is RefusalCode.MODEL_UNSUPPORTED
        with pytest.raises(UnknownEffortLevel) as excinfo:
            validate_effort("no-such-model", "high", _settings().effort_levels)
        assert refusal.detail == str(excinfo.value)

    def test_an_effort_the_model_lacks_is_refused_never_replaced(self) -> None:
        refusal = ClaudeBackend().resolve_model("claude-opus-5-5", "no-such-effort", _settings())
        assert not isinstance(refusal, ModelResolution)
        assert refusal.code is RefusalCode.EFFORT_UNSUPPORTED
        assert "no-such-effort" in refusal.detail

    def test_every_configured_pair_is_served(self) -> None:
        settings = _settings()
        for model, efforts in settings.effort_levels.items():
            for effort in efforts:
                got = ClaudeBackend().resolve_model(model, effort, settings)
                assert got == ModelResolution(model=model, effort=effort)


class TestSessionsAndStreams:
    def test_a_session_is_found_under_the_accounts_own_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        account = tmp_path / ".claude_personal"
        (account / "projects" / "slug").mkdir(parents=True)
        (account / "projects" / "slug" / "s1.jsonl").write_text("{}\n")
        backend = ClaudeBackend()
        assert backend.session_exists("s1", str(account), None) is True
        assert backend.session_exists("s1", "", None) is False
        assert backend.session_exists("s2", str(account), None) is False
        assert backend.session_exists("s1", "~no-such-user-zz9/.claude", None) is False

    def test_an_account_run_as_another_user_looks_in_that_users_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dispatch runs it through ``sudo -n -u`` with no CLAUDE_CONFIG_DIR, so claude
        keeps its sessions in that user's ``~/.claude``, not the supervisor's."""
        import pwd
        from types import SimpleNamespace

        from ._fake_sudo import install

        home, bobs = tmp_path / "home", tmp_path / "bobs-home"
        monkeypatch.setenv("HOME", str(home))
        install(monkeypatch)
        monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(bobs)))
        for root in (home / ".claude", bobs / ".claude"):
            (root / "projects" / "slug").mkdir(parents=True)
        (home / ".claude" / "projects" / "slug" / "mine.jsonl").write_text("{}\n")
        (bobs / ".claude" / "projects" / "slug" / "theirs.jsonl").write_text("{}\n")
        backend = ClaudeBackend()
        assert backend.session_exists("mine", "", "bob") is False
        assert backend.session_exists("theirs", "", "bob") is True
        assert backend.session_exists("theirs", "", None) is False

    def test_an_unusable_config_dir_says_why_at_debug(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("DEBUG", logger="claude_task_runner.backends.claude"):
            assert ClaudeBackend().session_exists("s1", "~no-such-user-zz9/.claude", None) is False
        assert [r.getMessage() for r in caplog.records] == [
            "no session s1: the account's config_dir is unusable: config_dir "
            "'~no-such-user-zz9/.claude' cannot be expanded: Could not determine home directory."
        ]

    def test_the_stream_is_the_one_the_runner_always_read(self) -> None:
        lines = [
            '{"type":"system","subtype":"init","session_id":"sess-9"}',
            '{"type":"assistant","message":{"usage":{"input_tokens":3,"output_tokens":4}}}',
            '{"type":"result","subtype":"success","stop_reason":"end_turn","total_cost_usd":0.5}',
            "not json",
        ]
        want, got = StreamSummary(), StreamSummary()
        want_events = list(parse_lines(lines, summary=want))
        got_events = list(ClaudeBackend().parse_lines(lines, summary=got))
        assert got_events == want_events
        assert got == want
        assert got.session_id == "sess-9"
        assert got.cumulative_usage.input_tokens == 3
        assert got.skipped_lines == 1

    def test_prepare_initialises_the_account_for_the_working_dir(self, tmp_path: Path) -> None:
        task = Task(id="t", title="t", prompt="p", working_dir=tmp_path)
        plan = SpawnPlan(ResumeStrategy.FRESH, None, "p", [])

        def request(
            config_dir: str, task: Task = task, linux_user: str | None = None
        ) -> SpawnRequest:
            return SpawnRequest(
                task=task,
                plan=plan,
                executable="claude",
                add_dirs=[],
                model=task.model,
                effort=task.effort,
                config_dir=config_dir,
                linux_user=linux_user,
            )

        with patch("claude_task_runner.claude_init.ensure_initialized") as ensure:
            ClaudeBackend().prepare(request(""))
            ClaudeBackend().prepare(request("/some/dir"))
            ClaudeBackend().prepare(request("", linux_user="bob"))
            # A task with no working dir is trusted where the supervisor runs.
            ClaudeBackend().prepare(request("", Task(id="u", title="u", prompt="p")))
        assert [c.args for c in ensure.call_args_list] == [
            (None, tmp_path, None),
            ("/some/dir", tmp_path, None),
            (None, tmp_path, "bob"),
            (None, Path.cwd(), None),
        ]


class TestDoctor:
    def test_the_checks_are_the_claude_ones_in_the_old_order(self) -> None:
        settings = _settings().model_copy(
            update={
                "claude": _settings().claude.model_copy(update={"executable": "no-such-exe-zz9"})
            }
        )
        names: list[Any] = [
            check().name
            for check in ClaudeBackend().doctor_checks(settings, Path("/nonexistent-queue"))
        ]
        assert names == ["claude_binary", "effort_levels_cli"]


class TestFindingASession:
    def test_a_projects_tree_that_cannot_be_searched_is_an_error_not_no_session(
        self, tmp_path: Path
    ) -> None:
        from claude_task_runner.backends.claude import session_jsonl_exists
        from claude_task_runner.runner.session import SessionLookupError

        projects = tmp_path / "projects"
        (projects / "slug").mkdir(parents=True)
        (projects / "slug" / "abc.jsonl").write_text("{}")
        assert session_jsonl_exists("abc", claude_projects_dir=projects) is True
        projects.chmod(0o000)
        try:
            with pytest.raises(SessionLookupError, match=r"cannot search .*projects.*abc"):
                session_jsonl_exists("abc", claude_projects_dir=projects)
        finally:
            projects.chmod(0o755)

    @pytest.mark.parametrize("bad", ["", ".", "..", "../x", "a/b", "a\0b"])
    def test_an_id_that_is_not_one_file_name_is_not_looked_up(
        self, tmp_path: Path, bad: str
    ) -> None:
        from claude_task_runner.backends.claude import session_jsonl_exists

        projects = tmp_path / "projects"
        (projects / "slug").mkdir(parents=True)
        (tmp_path / "x.jsonl").write_text("{}")
        assert session_jsonl_exists(bad, claude_projects_dir=projects) is False
