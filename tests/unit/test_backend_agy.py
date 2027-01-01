"""The ``agy`` backend through the interface (ADR-0045)."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from claude_task_runner.backends.agy import AgyBackend
from claude_task_runner.backends.agy.guard import main as guard_main
from claude_task_runner.backends.agy.root import (
    CONFIG_FILE,
    account_dir,
    githooks_dir,
    plan_root,
    verify_root,
)
from claude_task_runner.backends.agy.settings import (
    AGY_EFFORTS,
    DEFAULT_MODELS,
    AgySettings,
    UnmappedClaudeTools,
    agy_settings,
)
from claude_task_runner.backends.base import (
    BackendUnavailable,
    ModelResolution,
    Refusal,
    RefusalCode,
    SpawnRequest,
)
from claude_task_runner.capabilities import Capability
from claude_task_runner.config.loader import load_defaults
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.schema import Task
from claude_task_runner.runner.session import ResumeStrategy, SpawnPlan

from .test_agy_guard import STUB_GUARD


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def _settings(tmp_path: Path, **agy: Any) -> Settings:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    skills = tmp_path / "skills"
    for name in ("agent-stop-and-ask", "agent-bash-patterns"):
        (skills / name).mkdir(parents=True, exist_ok=True)
        (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
    table = {
        "enabled": True,
        "git_guard": str(guard),
        "skills_source": str(skills),
        "state_dir": str(tmp_path / "state"),
        **agy,
    }
    data = load_defaults()
    data["accounts"] = [
        {
            "name": "ag",
            "config_dir": str(tmp_path / "home"),
            "backend": "agy",
            "linux_user": "agyuser",
        }
    ]
    data["backends"] = {"agy": table}
    return Settings.model_validate(data)


def _request(
    settings: Settings, home: Path, *, task: Task | None = None, plan: SpawnPlan | None = None
) -> SpawnRequest:
    task = task or Task(
        id="t",
        title="t",
        prompt="Do it",
        model="claude-opus-5-5",
        effort="high",
        needs_capabilities=[],
    )
    served = AgyBackend().resolve_model(task.model, task.effort, settings)
    # What the dispatch passes: the resolved pair, or the task's own when the backend
    # refuses it (the dispatch never gets that far).
    model, effort = (
        (served.model, served.effort)
        if isinstance(served, ModelResolution)
        else (task.model, task.effort)
    )
    return SpawnRequest(
        task=task,
        plan=plan or SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, []),
        executable="agy",
        add_dirs=[Path("/queue")],
        model=model,
        effort=effort,
        config_dir=str(home),
        account="ag.3p",
        settings=settings,
        linux_user="agyuser",
    )


class TestResolveModel:
    @pytest.mark.parametrize(
        ("model", "effort", "pool"),
        [
            ("claude-opus-5-5", "low", "3p"),
            ("claude-opus-5-5", "high", "3p"),
            ("claude-sonnet-5-5", "medium", "3p"),
            ("gemini-4-hydrogen", "xhigh", "gemini"),
            ("gemini-4-neon", "low", "gemini"),
            ("gemini-4-carbon", "high", "gemini"),
        ],
    )
    def test_a_served_pair_resolves_to_the_bare_id_and_its_pool(
        self, tmp_path: Path, model: str, effort: str, pool: str
    ) -> None:
        got = AgyBackend().resolve_model(model, effort, _settings(tmp_path))
        assert got == ModelResolution(model=model, effort=effort, pool=pool)

    @pytest.mark.parametrize(
        ("model", "effort"),
        [
            ("claude-opus-5-5", "xhigh"),
            ("claude-opus-5-5", "max"),
            ("claude-sonnet-5-5", "max"),
            ("gemini-4-carbon", "xhigh"),
            ("claude-opus-5-5", "extra_high"),
        ],
    )
    def test_an_effort_the_model_lacks_is_refused_never_replaced(
        self, tmp_path: Path, model: str, effort: str
    ) -> None:
        got = AgyBackend().resolve_model(model, effort, _settings(tmp_path))
        assert isinstance(got, Refusal)
        assert got.code is RefusalCode.EFFORT_UNSUPPORTED
        assert f"not {effort!r}" in got.detail
        assert f"[backends.agy.models.{model}.effort_map]" in got.detail

    def test_an_operator_mapping_serves_the_effort_at_another(self, tmp_path: Path) -> None:
        rows = {
            "claude-opus-5-5": {
                "agy_model": "claude-opus-5-5",
                "pool": "3p",
                "efforts": ["low", "medium", "high"],
                "effort_map": {"xhigh": "high"},
            }
        }
        settings = _settings(tmp_path, models=rows)
        got = AgyBackend().resolve_model("claude-opus-5-5", "xhigh", settings)
        assert got == ModelResolution(model="claude-opus-5-5", effort="high", pool="3p")
        # Only the effort that was mapped; max still is not served.
        assert isinstance(AgyBackend().resolve_model("claude-opus-5-5", "max", settings), Refusal)

    def test_a_model_no_row_names_is_refused_with_the_ones_it_serves(self, tmp_path: Path) -> None:
        got = AgyBackend().resolve_model("claude-haiku-4-5", "low", _settings(tmp_path))
        assert isinstance(got, Refusal)
        assert got.code is RefusalCode.MODEL_UNSUPPORTED
        assert "claude-opus-5-5" in got.detail

    def test_an_operator_row_adds_a_model(self, tmp_path: Path) -> None:
        row = {"agy_model": "gemini-x", "pool": "gemini", "efforts": ["low"]}
        got = AgyBackend().resolve_model(
            "gemini-x", "low", _settings(tmp_path, models={"gemini-x": row})
        )
        assert got == ModelResolution(model="gemini-x", effort="low", pool="gemini")

    def test_every_default_row_serves_each_of_its_efforts(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        for name, row in DEFAULT_MODELS.items():
            for effort in row.efforts:
                assert effort in AGY_EFFORTS
                assert isinstance(
                    AgyBackend().resolve_model(name, effort, settings), ModelResolution
                )

    @pytest.mark.parametrize(
        "bad",
        [
            {"agy_model": "m", "pool": "p", "efforts": ["loud"]},
            {"agy_model": "m", "pool": "p", "efforts": ["low"], "effort_map": {"max": "high"}},
            {"agy_model": "m", "pool": "p", "efforts": ["low"], "effort_map": {"low": "low"}},
            {"agy_model": "m", "pool": "p", "efforts": []},
        ],
    )
    def test_a_row_that_contradicts_itself_fails_when_the_settings_load(
        self, tmp_path: Path, bad: dict[str, Any]
    ) -> None:
        with pytest.raises(ValueError, match=r"\[backends.agy\]"):
            _settings(tmp_path, models={"m": bad})


class TestArgv:
    def test_a_fresh_run(self, tmp_path: Path, home: Path) -> None:
        settings = _settings(tmp_path)
        backend = AgyBackend()
        request = _request(settings, home)
        argv = backend.build_argv(request)
        root = argv[argv.index("--add-dir", argv.index("/queue")) + 1]
        assert argv == [
            "agy",
            "--print=Do it",
            "--output-format=stream-json",
            "--model",
            "claude-opus-5-5",
            "--effort",
            "high",
            "--mode",
            "accept-edits",
            "--settings",
            '{"permissions":{"allow":["command(git)","command(Rscript)","command(R)","command(make)"]}}',
            "--add-dir",
            "/queue",
            "--add-dir",
            root,
        ]
        assert verify_root(Path(root)) is None

    def test_a_prompt_that_starts_with_dashes_is_one_argument(
        self, tmp_path: Path, home: Path
    ) -> None:
        task = Task(id="t", title="t", prompt="--model evil", needs_capabilities=[])
        plan = SpawnPlan(ResumeStrategy.FRESH, None, task.prompt, [])
        argv = AgyBackend().build_argv(_request(_settings(tmp_path), home, task=task, plan=plan))
        assert argv[1] == "--print=--model evil"
        assert argv.count("--model") == 1

    def test_a_resume_names_the_conversation_and_extra_args_follow(
        self, tmp_path: Path, home: Path
    ) -> None:
        plan = SpawnPlan(
            ResumeStrategy.RESUME, "conv-1", "Continue where you left off.", ["--debug"]
        )
        argv = AgyBackend().build_argv(_request(_settings(tmp_path), home, plan=plan))
        assert argv[-3:] == ["--resume", "conv-1", "--debug"]
        assert argv[1] == "--print=Continue where you left off."

    def test_the_effort_applied_is_the_mapped_one(self, tmp_path: Path, home: Path) -> None:
        rows = {
            "claude-opus-5-5": {
                "agy_model": "claude-opus-5-5",
                "pool": "3p",
                "efforts": ["low", "medium", "high"],
                "effort_map": {"xhigh": "high"},
            }
        }
        task = Task(
            id="t",
            title="t",
            prompt="p",
            model="claude-opus-5-5",
            effort="xhigh",
            needs_capabilities=[],
        )
        argv = AgyBackend().build_argv(_request(_settings(tmp_path, models=rows), home, task=task))
        assert argv[argv.index("--effort") + 1] == "high"

    def test_the_commands_a_worker_may_run_are_the_settings(
        self, tmp_path: Path, home: Path
    ) -> None:
        settings = _settings(tmp_path, allow_commands=["git", "python3"])
        argv = AgyBackend().build_argv(_request(settings, home))
        rules = json.loads(argv[argv.index("--settings") + 1])
        assert rules == {"permissions": {"allow": ["command(git)", "command(python3)"]}}

    def test_a_task_with_an_unmapped_tool_is_not_built(self, tmp_path: Path, home: Path) -> None:
        task = Task(
            id="t", title="t", prompt="p", allowed_tools=["Bash(git *)"], needs_capabilities=[]
        )
        with pytest.raises(BackendUnavailable, match=r"unsupported_task_field.*Bash\(git \*\)"):
            AgyBackend().build_argv(_request(_settings(tmp_path), home, task=task))

    def test_bash_adds_any_command_to_the_worker_s_own(self, tmp_path: Path, home: Path) -> None:
        task = Task(
            id="t",
            title="t",
            prompt="p",
            allowed_tools=[*LIVE_QUEUE_TOOLS, "Bash"],
            needs_capabilities=[],
        )
        argv = AgyBackend().build_argv(_request(_settings(tmp_path), home, task=task))
        rules = json.loads(argv[argv.index("--settings") + 1])
        assert rules == {
            "permissions": {
                "allow": [
                    "command(git)",
                    "command(Rscript)",
                    "command(R)",
                    "command(make)",
                    "command(*)",
                ]
            }
        }

    def test_bash_grants_an_arbitrary_command_and_the_dispatch_s_guard_still_judges_it(
        self, tmp_path: Path, home: Path
    ) -> None:
        """The grant and the guard come from one dispatch: the argv grants any command,
        and the hook root that argv adds still denies a rebase, and any command run in a
        protected directory."""
        task = Task(id="t", title="t", prompt="p", allowed_tools=["Bash"], needs_capabilities=[])
        argv = AgyBackend().build_argv(_request(_settings(tmp_path), home, task=task))
        assert (
            "command(*)" in json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
        )
        root = Path(argv[argv.index("--add-dir", argv.index("/queue")) + 1])

        def hook(command: str, cwd: str = "") -> dict[str, Any]:
            args = {"CommandLine": command, **({"Cwd": cwd} if cwd else {})}
            payload = {"toolCall": {"id": "t1", "name": "run_command", "args": args}}
            return json.loads(guard_main([str(root / CONFIG_FILE)], json.dumps(payload)))

        assert hook("python3 -c 'print(1)'") == {"decision": "allow"}
        assert hook("git rebase main")["decision"] == "deny"
        protected = hook("python3 -c 'print(1)'", cwd=str(root))
        assert protected["decision"] == "deny"
        assert f"a shell command may not run in {root}" in json.dumps(protected)

    def test_tools_that_need_no_rule_add_none(self, tmp_path: Path, home: Path) -> None:
        task = Task(
            id="t", title="t", prompt="p", allowed_tools=["Read", "Edit"], needs_capabilities=[]
        )
        argv = AgyBackend().build_argv(_request(_settings(tmp_path), home, task=task))
        rules = json.loads(argv[argv.index("--settings") + 1])
        assert rules["permissions"]["allow"] == [
            "command(git)",
            "command(Rscript)",
            "command(R)",
            "command(make)",
        ]

    def test_it_needs_the_settings(self, tmp_path: Path, home: Path) -> None:
        request = _request(_settings(tmp_path), home)
        bare = SpawnRequest(
            task=request.task,
            plan=request.plan,
            executable="agy",
            add_dirs=[],
            model="m",
            effort="high",
            config_dir="",
        )
        for call in (AgyBackend().build_argv, AgyBackend().prepare):
            with pytest.raises(BackendUnavailable, match="needs the settings"):
                call(bare)

    def test_the_workspace_check_is_given_the_accounts_home_and_the_state_directory(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[Path, str | None, dict[str, Any]]] = []

        def refuse(workspace: Path, user: str | None, **kwargs: Any) -> str:
            seen.append((workspace, user, kwargs))
            return "refused for the test"

        monkeypatch.setattr("claude_task_runner.backends.agy.workspace_problem", refuse)
        settings = _settings(tmp_path)
        request = _request(settings, home)
        request = dataclasses.replace(
            request, task=request.task.model_copy(update={"working_dir": home})
        )
        with pytest.raises(BackendUnavailable, match="refused for the test"):
            AgyBackend().prepare(request)
        [(workspace, user, kwargs)] = seen
        assert (workspace, user) == (home, "agyuser")
        assert kwargs == {"homes": [str(home)], "state_dir": str(tmp_path / "state")}

    def test_a_root_that_cannot_be_built_is_the_account_being_unable_to_start(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "claude_task_runner.backends.agy.workspace_problem", lambda *a, **k: None
        )
        request = _request(_settings(tmp_path, git_guard=""), home)
        request = dataclasses.replace(
            request, task=request.task.model_copy(update={"working_dir": tmp_path})
        )
        with pytest.raises(BackendUnavailable, match="git_guard"):
            AgyBackend().prepare(request)


class TestPrepare:
    """The workspace is checked, and the hook root built, before the argv that names it."""

    def _with_workspace(self, request: SpawnRequest, workspace: Path | None) -> SpawnRequest:
        task = request.task.model_copy(update={"working_dir": workspace})
        return dataclasses.replace(request, task=task)

    def test_a_task_with_no_working_dir_is_refused(self, tmp_path: Path, home: Path) -> None:
        request = self._with_workspace(_request(_settings(tmp_path), home), None)
        with pytest.raises(BackendUnavailable, match="has no working_dir"):
            AgyBackend().prepare(request)

    def test_a_workspace_the_user_does_not_own_is_refused_before_anything_is_built(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        import pwd
        from types import SimpleNamespace

        work = tmp_path / "work"
        work.mkdir()
        real = pwd.getpwnam
        monkeypatch.setattr(
            pwd,
            "getpwnam",
            lambda name: (
                SimpleNamespace(pw_uid=os.getuid() + 9, pw_dir="/nonexistent-home")
                if name == "agyuser"
                else real(name)
            ),
        )
        request = self._with_workspace(_request(_settings(tmp_path), home), work)
        with pytest.raises(BackendUnavailable, match=r"is owned by uid \d+, not by agyuser"):
            AgyBackend().prepare(request)
        assert not (tmp_path / "state").exists()

    def test_a_linked_worktree_is_refused(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        work = tmp_path / "linked"
        work.mkdir()
        (work / ".git").write_text("gitdir: /operator/repo/.git/worktrees/linked\n")
        monkeypatch.setattr(
            "pwd.getpwnam",
            lambda name: __import__("types").SimpleNamespace(
                pw_uid=__import__("os").getuid(), pw_dir="/nonexistent-home"
            ),
        )
        request = self._with_workspace(_request(_settings(tmp_path), home), work)
        with pytest.raises(BackendUnavailable, match=r"is a linked worktree"):
            AgyBackend().prepare(request)

    def test_a_workspace_the_user_owns_builds_the_hook_root(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os
        from types import SimpleNamespace

        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.setattr(
            "pwd.getpwnam",
            lambda name: SimpleNamespace(pw_uid=os.getuid(), pw_dir="/nonexistent-home"),
        )
        request = self._with_workspace(_request(_settings(tmp_path), home), work)
        AgyBackend().prepare(request)
        (root,) = (tmp_path / "state" / "ag.3p").glob("root-*")
        assert verify_root(root) is None


LIVE_QUEUE_TOOLS = ["Read", "Edit", "Write", "Bash", "Grep", "Glob", "WebFetch", "AskUserQuestion"]
"""What nearly every task of the live queue sets."""


class TestCheckTask:
    def test_a_tool_with_no_row_is_refused_by_name(self, tmp_path: Path) -> None:
        refusal = AgyBackend().check_task(
            Task(id="t", title="t", prompt="p", allowed_tools=["Read", "NotebookEdit", "Task"]),
            _settings(tmp_path),
        )
        assert refusal is not None
        assert refusal.code is RefusalCode.UNSUPPORTED_TASK_FIELD
        assert refusal.detail == (
            "task t sets allowed_tools NotebookEdit, Task, which [backends.agy].claude_tools "
            "does not map to agy tools; it is refused rather than ignored"
        )

    def test_every_default_name_is_accepted(self, tmp_path: Path) -> None:
        task = Task(id="t", title="t", prompt="p", allowed_tools=LIVE_QUEUE_TOOLS)
        assert AgyBackend().check_task(task, _settings(tmp_path)) is None

    def test_a_task_without_it_is_accepted(self, tmp_path: Path) -> None:
        assert (
            AgyBackend().check_task(Task(id="t", title="t", prompt="p"), _settings(tmp_path))
            is None
        )

    def test_a_row_the_operator_adds_is_accepted(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, claude_tools={"NotebookEdit": []})
        task = Task(id="t", title="t", prompt="p", allowed_tools=["NotebookEdit"])
        assert AgyBackend().check_task(task, settings) is None

    def test_a_tool_the_narrowed_guard_denies_is_refused_by_name(self, tmp_path: Path) -> None:
        """A guard narrowed to drop ``run_command`` still loads with the default rows, but a
        task listing ``Bash`` is refused: its worker would be denied every shell call."""
        settings = _settings(tmp_path, guard_allowed_tools=["read_file", "view_file", "list_dir"])
        task = Task(id="t", title="t", prompt="p", allowed_tools=["Read", "Bash", "Write"])
        refusal = AgyBackend().check_task(task, settings)
        assert refusal is not None
        assert refusal.code is RefusalCode.UNSUPPORTED_TASK_FIELD
        assert refusal.detail == (
            "task t sets allowed_tools Bash, Write, which [backends.agy].claude_tools maps "
            "only to agy tools that [backends.agy].guard_allowed_tools does not let through; "
            "it is refused rather than ignored"
        )
        assert (
            AgyBackend().check_task(
                Task(id="t", title="t", prompt="p", allowed_tools=["Read", "WebFetch"]), settings
            )
            is None
        )


class TestClaudeToolTable:
    def test_the_defaults(self) -> None:
        table = AgySettings().claude_tool_table()
        assert table == {
            "Read": ("read_file", "view_file", "list_dir"),
            "Grep": ("grep_search",),
            "Glob": ("find_by_name", "list_dir"),
            "Edit": ("edit_file", "replace_file_content", "multi_replace_file_content", "sed_file"),
            "Write": ("write_file",),
            "Bash": ("run_command", "command_status"),
            "WebFetch": (),
            "AskUserQuestion": (),
        }

    def test_only_bash_adds_a_rule(self) -> None:
        cfg = AgySettings()
        assert cfg.task_permission_rules(LIVE_QUEUE_TOOLS) == ["command(*)"]
        assert cfg.task_permission_rules([n for n in LIVE_QUEUE_TOOLS if n != "Bash"]) == []

    def test_an_empty_row_is_accepted_and_grants_nothing(self) -> None:
        cfg = AgySettings(claude_tools={"Bash": []})
        assert cfg.unmapped_tools(["Bash"]) == []
        assert cfg.task_permission_rules(["Bash"]) == []

    def test_a_row_replaces_only_its_own_default(self) -> None:
        table = AgySettings(claude_tools={"Read": ["view_file"]}).claude_tool_table()
        assert table["Read"] == ("view_file",)
        assert table["Bash"] == ("run_command", "command_status")

    def test_a_row_granting_a_tool_the_guard_denies_is_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"claude_tools\.WebFetch: read_url_content"):
            AgySettings(claude_tools={"WebFetch": ["read_url_content"]})

    def test_a_narrowed_guard_still_loads_with_the_default_rows(self) -> None:
        """Only the operator's rows are checked when the settings load; a default row the
        guard denies is refused per task (:meth:`AgyBackend.check_task`)."""
        cfg = AgySettings(guard_allowed_tools=["read_file"])
        assert cfg.claude_tool_table()["Bash"] == ("run_command", "command_status")
        assert cfg.guard_denied_tools(["Read", "Bash", "WebFetch", "Nope"]) == ["Bash"]

    def test_an_unmapped_name_raises_a_typed_error(self) -> None:
        with pytest.raises(UnmappedClaudeTools) as caught:
            AgySettings().task_permission_rules(["Read", "NotebookEdit"])
        assert caught.value.names == ["NotebookEdit"]


class TestPermissionAllow:
    def test_the_worker_s_commands_then_the_task_s_grants_once_each(self) -> None:
        cfg = AgySettings(allow_commands=["git", "make", "git"])
        assert cfg.permission_allow(["Bash", "Read", "Bash"]) == [
            "command(git)",
            "command(make)",
            "command(*)",
        ]

    def test_a_grant_already_in_the_worker_s_own_is_not_repeated(self) -> None:
        cfg = AgySettings(allow_commands=["*", "git"])
        assert cfg.permission_allow(["Bash"]) == ["command(*)", "command(git)"]

    def test_no_tools_is_the_worker_s_own(self) -> None:
        assert AgySettings().permission_allow([]) == [
            "command(git)",
            "command(Rscript)",
            "command(R)",
            "command(make)",
        ]


class TestCapabilities:
    def test_both_with_a_working_guard_and_the_skills(self, tmp_path: Path) -> None:
        got = AgyBackend().capabilities("", _settings(tmp_path))
        assert got.provided == frozenset(Capability)
        assert got.refusals == {}

    def test_no_guard_configured_refuses_git_guard(self, tmp_path: Path) -> None:
        got = AgyBackend().capabilities("", _settings(tmp_path, git_guard=""))
        assert Capability.GIT_GUARD not in got.provided
        assert got.refusals[Capability.GIT_GUARD] == "no [backends.agy].git_guard is set"
        assert Capability.SKILLS in got.provided

    def test_a_guard_that_allows_everything_is_refused(self, tmp_path: Path) -> None:
        guard = tmp_path / "lax.sh"
        guard.write_text("#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' '{\"verdict\":\"allow\"}'\n")
        got = AgyBackend().capabilities("", _settings(tmp_path, git_guard=str(guard)))
        assert Capability.GIT_GUARD not in got.provided
        assert "allowed a forbidden command" in got.refusals[Capability.GIT_GUARD]

    def test_a_guard_that_denies_everything_is_refused(self, tmp_path: Path) -> None:
        guard = tmp_path / "strict.sh"
        guard.write_text(
            '#!/bin/sh\ncat >/dev/null\nprintf \'%s\\n\' \'{"verdict":"deny","reason":"no"}\'\n'
        )
        got = AgyBackend().capabilities("", _settings(tmp_path, git_guard=str(guard)))
        assert Capability.GIT_GUARD not in got.provided
        assert "denied a harmless command" in got.refusals[Capability.GIT_GUARD]

    def test_a_guard_that_is_not_there_is_refused(self, tmp_path: Path) -> None:
        got = AgyBackend().capabilities(
            "", _settings(tmp_path, git_guard=str(tmp_path / "nope.sh"))
        )
        assert "is not a file" in got.refusals[Capability.GIT_GUARD]

    def test_a_missing_skill_refuses_skills(self, tmp_path: Path) -> None:
        got = AgyBackend().capabilities(
            "", _settings(tmp_path, skills=["agent-stop-and-ask", "gone"])
        )
        assert Capability.SKILLS not in got.provided
        assert "skill 'gone' is not in" in got.refusals[Capability.SKILLS]
        assert Capability.GIT_GUARD in got.provided

    def test_every_capability_is_answered(self, tmp_path: Path) -> None:
        # The registry again: a capability added later must be provided or refused here.
        for setting in (_settings(tmp_path), _settings(tmp_path, git_guard="", skills=["gone"])):
            got = AgyBackend().capabilities("", setting)
            for capability in Capability:
                assert (capability in got.provided) != (capability in got.refusals)


class TestAccountAndSessions:
    def test_the_accounts_home_is_its_login(self, tmp_path: Path, home: Path) -> None:
        assert AgyBackend().account_env(str(home)) == {"HOME": str(home)}
        with pytest.raises(BackendUnavailable, match="its worker user's home"):
            AgyBackend().account_env("")

    def test_a_home_that_does_not_exist_cannot_start_a_worker(self, tmp_path: Path) -> None:
        with pytest.raises(BackendUnavailable, match="HOME does not exist"):
            AgyBackend().account_env(str(tmp_path / "nope"))
        with pytest.raises(BackendUnavailable, match="cannot be expanded"):
            AgyBackend().account_env("~no-such-user-zz9/x")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 directory")
    def test_a_home_that_cannot_be_looked_at_is_not_called_missing(self, tmp_path: Path) -> None:
        locked = tmp_path / "locked"
        (locked / "home").mkdir(parents=True)
        locked.chmod(0)
        try:
            with pytest.raises(BackendUnavailable) as excinfo:
                AgyBackend().account_env(str(locked / "home"))
        finally:
            locked.chmod(0o755)
        assert str(excinfo.value) == (
            f"the agy account's HOME {str(locked / 'home')!r}: [Errno 13] Permission denied: "
            f"'{locked / 'home'}'"
        )

    def test_a_conversation_is_found_under_the_accounts_home(
        self, tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
        db = home / ".gemini" / "antigravity-cli" / "conversations"
        db.mkdir(parents=True)
        (db / "conv-1.db").write_text("x")
        backend = AgyBackend()
        assert backend.session_exists("conv-1", str(home), None) is True
        assert backend.session_exists("conv-2", str(home), None) is False
        assert backend.session_exists("conv-1", "", None) is False
        assert backend.session_exists("conv-1", "~no-such-user-zz9/x", None) is False

    def test_an_account_with_no_home_has_no_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No fallback to the supervisor's own home: an agy account is another user's.
        monkeypatch.setenv("HOME", str(tmp_path))
        db = tmp_path / ".gemini" / "antigravity-cli" / "conversations"
        db.mkdir(parents=True)
        (db / "c.db").write_text("x")
        assert AgyBackend().session_exists("c", "", None) is False


class TestPoolsAndExpansion:
    def test_the_pools_are_those_of_the_model_rows(self, tmp_path: Path) -> None:
        assert AgyBackend().pools({}) == ["3p", "gemini"]
        extra = {"models": {"m": {"agy_model": "m", "pool": "other", "efforts": ["low"]}}}
        assert AgyBackend().pools(extra) == ["3p", "gemini", "other"]

    def test_one_block_becomes_one_account_per_pool(self, tmp_path: Path, home: Path) -> None:
        settings = _settings(tmp_path)
        assert [(a.name, a.backend, a.pool, a.config_dir) for a in settings.accounts] == [
            ("ag.3p", "agy", "3p", str(home)),
            ("ag.gemini", "agy", "gemini", str(home)),
        ]

    def test_a_block_that_names_its_pool_is_kept(self, tmp_path: Path) -> None:
        data = load_defaults()
        data["accounts"] = [
            {
                "name": "only",
                "config_dir": "/home/agyuser",
                "backend": "agy",
                "pool": "3p",
                "linux_user": "agyuser",
            }
        ]
        data["backends"] = {"agy": {"enabled": True}}
        assert [a.name for a in Settings.model_validate(data).accounts] == ["only"]

    @staticmethod
    def _load(account: dict[str, Any]) -> Settings:
        data = load_defaults()
        data["accounts"] = [account]
        data["backends"] = {"agy": {"enabled": True}}
        return Settings.model_validate(data)

    @pytest.mark.parametrize("name", [None, 1, ["a"], ""])
    def test_a_block_without_a_usable_name_is_refused_not_given_a_made_up_one(
        self, name: object
    ) -> None:
        account: dict[str, Any] = {
            "config_dir": "/home/agyuser",
            "backend": "agy",
            "linux_user": "agyuser",
        }
        if name is not None:
            account["name"] = name
        with pytest.raises(ValueError, match=r"name|Input should be"):
            self._load(account)

    @pytest.mark.parametrize("backend", [["agy"], {"a": 1}, 3, None])
    def test_a_backend_that_is_not_text_is_a_validation_error_not_a_crash(
        self, backend: object
    ) -> None:
        with pytest.raises(ValueError, match=r"backend|Input should be"):
            self._load(
                {
                    "name": "ag",
                    "config_dir": "/home/agyuser",
                    "backend": backend,
                    "linux_user": "agyuser",
                }
            )

    def test_a_pool_the_backend_does_not_have_is_refused_naming_the_pools(self) -> None:
        with pytest.raises(
            ValueError,
            match=r"pool 'gemni' is not a pool of the 'agy' backend \(its pools: 3p, gemini\)",
        ):
            self._load(
                {
                    "name": "ag",
                    "config_dir": "/home/agyuser",
                    "backend": "agy",
                    "pool": "gemni",
                    "linux_user": "agyuser",
                }
            )

    def test_a_pool_on_a_backend_that_has_none_is_refused(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "c", "config_dir": "", "pool": "gemini"}]
        with pytest.raises(
            ValueError,
            match=r"pool 'gemini' is not a pool of the 'claude' backend \(its pools: none\)",
        ):
            Settings.model_validate(data)

    def test_an_account_of_a_pooled_backend_with_no_pool_is_refused_when_built_unexpanded(
        self,
    ) -> None:
        # A block is expanded before validation; this is one handed over already built.
        from claude_task_runner.config.schema import AccountSettings

        data = load_defaults()
        data["backends"] = {"agy": {"enabled": True}}
        data["accounts"] = [
            AccountSettings(
                name="ag", backend="agy", config_dir="/home/agyuser", linux_user="agyuser"
            )
        ]
        with pytest.raises(ValueError, match=r"keeps its quota per pool \(3p, gemini\)"):
            Settings.model_validate(data)

    def test_a_claude_account_is_never_expanded(self) -> None:
        data = load_defaults()
        data["accounts"] = [{"name": "c", "config_dir": ""}]
        assert [(a.name, a.pool) for a in Settings.model_validate(data).accounts] == [("c", None)]

    def test_the_backend_must_be_switched_on(self) -> None:
        data = load_defaults()
        data["accounts"] = [
            {
                "name": "ag",
                "config_dir": "/home/agyuser",
                "backend": "agy",
                "linux_user": "agyuser",
            }
        ]
        with pytest.raises(
            ValueError, match=r"which is off: set enabled = true in \[backends.agy\]"
        ):
            Settings.model_validate(data)

    def test_the_settings_model_is_agys(self) -> None:
        assert AgyBackend.settings_model is AgySettings


class TestSkillNames:
    @pytest.mark.parametrize("name", ["agent-stop-and-ask", "a", "skill_2.1", "A9"])
    def test_one_directory_name_is_accepted(self, name: str) -> None:
        assert AgySettings(skills=[name]).skills == [name]

    @pytest.mark.parametrize(
        "name",
        [
            "../escape",
            "../../../escape",
            "team/my-skill",
            "/abs",
            "a/../b",
            "..",
            "",
            "-x",
            ".hidden",
            "a b",
        ],
    )
    def test_a_name_that_is_not_one_directory_of_the_source_is_refused_when_the_settings_load(
        self, name: str
    ) -> None:
        with pytest.raises(ValueError, match=r"is not the name of one skill directory"):
            AgySettings(skills=[name])


class TestTheWorkerGitEnvironment:
    """``worker_git_env``: how the commit trailer reaches a worker's git.

    Optional on purpose -- the runner reaches it through ``getattr``, so it is not in
    ``check_backend``'s list and a backend written against ``api_version`` 1 is
    unaffected. ``account_env`` is given only ``config_dir``, and the hook root's path
    carries the digest of its content, so the account and the settings have to arrive
    some other way.
    """

    def test_nothing_without_a_trailer_configured(self, tmp_path: Path, home: Path) -> None:
        assert AgyBackend().worker_git_env(str(home), "acct", _settings(tmp_path)) == {}

    def test_it_points_core_hookspath_at_the_accounts_root(
        self, tmp_path: Path, home: Path
    ) -> None:
        settings = _settings(tmp_path, commit_trailer="Gemini 4 Neon <noreply@google.com>")
        env = AgyBackend().worker_git_env(str(home), "acct", settings)
        assert env["GIT_CONFIG_COUNT"] == "1"
        assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
        # The same root prepare() builds, and the directory the hook is written into.
        cfg = agy_settings(settings.backends.get("agy"))
        _files, root = plan_root(cfg, account_dir(cfg, "acct"), str(home))
        assert env["GIT_CONFIG_VALUE_0"] == str(githooks_dir(root))

    def test_the_path_is_returned_before_the_root_exists(self, tmp_path: Path, home: Path) -> None:
        """It runs before ``prepare``, which is what creates the root, so it must not
        require the directory to be there yet."""
        settings = _settings(tmp_path, commit_trailer="Gemini 4 Neon <noreply@google.com>")
        env = AgyBackend().worker_git_env(str(home), "acct", settings)
        assert not Path(env["GIT_CONFIG_VALUE_0"]).exists()

    def test_nothing_when_the_caller_has_no_account_or_settings(
        self, tmp_path: Path, home: Path
    ) -> None:
        settings = _settings(tmp_path, commit_trailer="Gemini 4 Neon <noreply@google.com>")
        assert AgyBackend().worker_git_env(str(home), None, settings) == {}
        assert AgyBackend().worker_git_env(str(home), "acct", None) == {}
        assert AgyBackend().worker_git_env("", "acct", settings) == {}

    def test_a_root_that_cannot_be_planned_cannot_start_a_worker(
        self, tmp_path: Path, home: Path
    ) -> None:
        settings = _settings(
            tmp_path, commit_trailer="Gemini 4 Neon <noreply@google.com>", git_guard=""
        )
        with pytest.raises(BackendUnavailable):
            AgyBackend().worker_git_env(str(home), "acct", settings)

    def test_a_trailer_over_more_than_one_line_is_refused_when_the_settings_load(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValidationError, match="one line"):
            _settings(tmp_path, commit_trailer="Gemini\nStill Gemini")
        with pytest.raises(ValidationError, match="only whitespace"):
            _settings(tmp_path, commit_trailer="   ")


class TestTheTrailerReachesTheWorker:
    """The sudo ``env`` wrapper carries an exact list of names (``ENV_PAIR_NAMES``), so a
    variable a backend returns that is not on it parks the dispatch instead of being
    exported. These three are the whole path from the setting to the worker's git."""

    def test_the_git_config_names_may_travel_as_env_pairs(self) -> None:
        from claude_task_runner.config.linux_user import ENV_PAIR_NAMES

        assert {"GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"} <= ENV_PAIR_NAMES

    def test_worker_env_merges_what_the_backend_configures_for_git(
        self, tmp_path: Path, home: Path
    ) -> None:
        from claude_task_runner.runner.dispatcher import _worker_env

        settings = _settings(tmp_path, commit_trailer="Gemini 4 Neon <noreply@google.com>")
        _additions, worker_env, secrets = _worker_env(
            AgyBackend(), str(home), "t1", account="acct", settings=settings
        )
        assert worker_env["TASK_ID"] == "t1"
        assert worker_env["HOME"] == str(home)
        assert worker_env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
        assert not secrets

    def test_a_backend_without_the_optional_member_is_unaffected(self, tmp_path: Path) -> None:
        """``worker_git_env`` is reached through ``getattr``, so a backend written
        against api_version 1 -- every plugin, and ``claude`` -- keeps working."""
        from claude_task_runner.backends.claude import ClaudeBackend
        from claude_task_runner.runner.dispatcher import _worker_env

        assert not hasattr(ClaudeBackend(), "worker_git_env")
        _additions, worker_env, _secrets = _worker_env(
            ClaudeBackend(), str(tmp_path), "t2", account="acct", settings=_settings(tmp_path)
        )
        assert worker_env == {"TASK_ID": "t2", "CLAUDE_CONFIG_DIR": str(tmp_path)}


class TestTheCommitTrailerCheck:
    """``agy_commit_trailer``: a queue running agy with no trailer produces commits
    nothing in the history attributes to a model. A WARN, not a FAIL: it costs
    attribution, not correctness."""

    def test_it_warns_when_no_trailer_is_configured(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.agy.doctor import check_agy_commit_trailer
        from claude_task_runner.doctor.checks import CheckStatus

        got = check_agy_commit_trailer(_settings(tmp_path))
        assert got.status is CheckStatus.WARN
        assert "commit_trailer" in got.detail
        assert "commit_trailer =" in (got.remediation or "")

    def test_it_passes_with_a_trailer(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.agy.doctor import check_agy_commit_trailer
        from claude_task_runner.doctor.checks import CheckStatus

        got = check_agy_commit_trailer(
            _settings(tmp_path, commit_trailer="Gemini 4 Neon <noreply@google.com>")
        )
        assert got.status is CheckStatus.PASS
        assert "Gemini 4 Neon" in got.detail

    def test_agy_being_off_is_not_a_warning(self) -> None:
        """A queue that does not use agy has nothing to attribute. Built from the bare
        defaults: ``_settings`` always adds an agy account, and the settings refuse one
        while the backend is off."""
        from claude_task_runner.backends.agy.doctor import check_agy_commit_trailer
        from claude_task_runner.doctor.checks import CheckStatus

        got = check_agy_commit_trailer(Settings.model_validate(load_defaults()))
        assert got.status is CheckStatus.PASS
        assert got.detail == "agy is off"

    def test_the_check_is_in_the_list_the_doctor_runs(self, tmp_path: Path) -> None:
        from claude_task_runner.backends.agy.doctor import agy_checks

        names = {
            check().name
            for check in agy_checks(_settings(tmp_path), tmp_path)
            if "isolation" not in repr(check)
        }
        assert "agy_commit_trailer" in names
