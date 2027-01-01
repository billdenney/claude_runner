"""The per-account root ``agy`` loads its guard and skills from (ADR-0045)."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from claude_task_runner.backends.agy import guard as guard_module
from claude_task_runner.backends.agy import root as root_module
from claude_task_runner.backends.agy.guard import DENY_ON_ERROR, GuardConfig
from claude_task_runner.backends.agy.root import (
    HOOK_TIMEOUT_S,
    RootError,
    ensure_root,
    hook_command,
    hooks_text,
    read_root,
    verify_account,
    verify_root,
)
from claude_task_runner.backends.agy.settings import AgySettings

from ._fs_faults import NOT_ROOT
from .test_agy_guard import STUB_GUARD


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def settings(tmp_path: Path) -> AgySettings:
    guard = tmp_path / "git-guard.sh"
    guard.write_text(STUB_GUARD)
    skills = tmp_path / "skills"
    for name in ("agent-stop-and-ask", "agent-bash-patterns"):
        (skills / name / "references").mkdir(parents=True)
        (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nBody\n")
        (skills / name / "references" / "x.md").write_text("ref\n")
    return AgySettings(
        enabled=True,
        git_guard=str(guard),
        skills_source=str(skills),
        state_dir=str(tmp_path / "state"),
        guard_python=sys.executable,
    )


def _build(settings: AgySettings, home: Path, account: str = "acct") -> Path:
    return ensure_root(settings, account, str(home))


def _tamper(root: Path, name: str, data: bytes) -> None:
    """Change a file the way the owner of the root could."""
    root.chmod(0o755)
    target = root / name
    target.parent.chmod(0o755)
    if target.exists():
        target.chmod(0o644)
    target.write_bytes(data)


class TestBuild:
    def test_it_writes_the_hook_the_guard_its_script_the_config_and_the_skills(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        assert sorted(read_root(root).files) == [
            ".agents/git-guard.sh",
            ".agents/guard.json",
            ".agents/guard.py",
            ".agents/hooks.json",
            ".agents/skills/agent-bash-patterns/SKILL.md",
            ".agents/skills/agent-bash-patterns/references/x.md",
            ".agents/skills/agent-stop-and-ask/SKILL.md",
            ".agents/skills/agent-stop-and-ask/references/x.md",
        ]
        assert root.parent == Path(settings.state_dir) / "acct"
        assert root.name.startswith("root-")

    def test_what_the_hook_runs_is_a_copy_not_the_runners_source_or_the_operators_script(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        assert (root / ".agents/guard.py").read_bytes() == Path(guard_module.__file__).read_bytes()
        assert (root / ".agents/git-guard.sh").read_bytes() == Path(settings.git_guard).read_bytes()
        hooks = json.loads((root / ".agents/hooks.json").read_text())
        command = hooks["guard"]["PreToolUse"][0]["hooks"][0]["command"]
        assert str(root / ".agents/guard.py") in command
        assert " -m " not in command  # not a module found through sys.path
        assert settings.git_guard not in command
        assert str(Path(guard_module.__file__).parent) not in command

    def test_the_hook_is_one_wildcard_pretooluse_group_that_ends_in_a_deny(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        hooks = json.loads((root / ".agents/hooks.json").read_text())
        (group,) = hooks["guard"]["PreToolUse"]
        assert group["matcher"] == "*"
        (hook,) = group["hooks"]
        assert (hook["type"], hook["timeout"]) == ("command", HOOK_TIMEOUT_S)
        assert hook["timeout"] < 30  # agy ends a hook at 30 s and then lets the call through
        assert hook["command"].endswith(f"|| printf '%s\\n' '{DENY_ON_ERROR}'")
        assert f"{sys.executable} -I " in hook["command"]
        assert (root / ".agents/hooks.json").read_text() == hooks_text(root, sys.executable)

    def test_the_guard_config_protects_the_state_directory_and_agys_own_config(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        config = GuardConfig.from_json((root / ".agents/guard.json").read_text())
        assert config.protected == (settings.state_dir, str(home / ".gemini"))
        assert config.home == str(home)
        assert config.hook_python == sys.executable
        assert "run_command" in config.allowed_tools

    @NOT_ROOT
    def test_everything_in_it_is_read_only(self, settings: AgySettings, home: Path) -> None:
        root = _build(settings, home)
        for entry in (root, *root.rglob("*")):
            assert not os.access(entry, os.W_OK), entry
            if entry.is_file():
                assert stat.S_IMODE(entry.stat().st_mode) == 0o444
        with pytest.raises(PermissionError):
            (root / ".agents" / "hooks.json").write_text("{}")
        with pytest.raises(PermissionError):
            (root / "new-file").write_text("x")

    def test_the_same_settings_find_the_same_root_and_a_changed_one_builds_another(
        self, settings: AgySettings, home: Path
    ) -> None:
        first = _build(settings, home)
        assert _build(settings, home) == first
        narrower = settings.model_copy(update={"guard_allowed_tools": ["run_command"]})
        assert _build(narrower, home) != first
        assert first.is_dir()  # the earlier root is left for any worker still using it

    def test_a_changed_guard_script_or_interpreter_builds_another_root(
        self, settings: AgySettings, home: Path
    ) -> None:
        first = _build(settings, home)
        Path(settings.git_guard).write_text(STUB_GUARD + "# changed\n")
        second = _build(settings, home)
        assert second != first
        other_python = settings.model_copy(update={"guard_python": "/usr/bin/python3"})
        assert _build(other_python, home) not in (first, second)

    def test_each_account_has_its_own_directory(self, settings: AgySettings, home: Path) -> None:
        assert _build(settings, home, "a").parent != _build(settings, home, "b").parent

    def test_no_staging_directory_is_left_behind(self, settings: AgySettings, home: Path) -> None:
        root = _build(settings, home)
        assert [p.name for p in root.parent.iterdir()] == [root.name]


class TestRefusals:
    def test_no_guard_set(self, settings: AgySettings, home: Path) -> None:
        with pytest.raises(RootError, match=r"no \[backends.agy\].git_guard is set"):
            _build(settings.model_copy(update={"git_guard": ""}), home)

    def test_a_guard_that_is_not_a_file(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        with pytest.raises(RootError, match=r"is not a file"):
            _build(settings.model_copy(update={"git_guard": str(tmp_path / "gone.sh")}), home)

    def test_a_skill_that_is_missing(self, settings: AgySettings, home: Path) -> None:
        with pytest.raises(RootError, match=r"skill 'no-such-skill' is not in"):
            _build(settings.model_copy(update={"skills": ["no-such-skill"]}), home)

    def test_a_path_that_cannot_be_expanded(self, settings: AgySettings, home: Path) -> None:
        with pytest.raises(RootError, match=r"cannot be expanded"):
            _build(settings.model_copy(update={"state_dir": "~no-such-user-zz9/agy"}), home)
        with pytest.raises(RootError, match=r"cannot be expanded"):
            _build(settings.model_copy(update={"read_roots": ["~no-such-user-zz9/x"]}), home)

    def test_a_state_directory_that_cannot_be_made(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("x")
        with pytest.raises(RootError, match=r"cannot build a hook root"):
            _build(settings.model_copy(update={"state_dir": str(blocker / "agy")}), home)


class TestTheHookCommand:
    """Run the command as ``agy`` does: through a shell, from the workspace."""

    PAYLOAD = json.dumps(
        {"toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "git status"}}}
    )
    FORBIDDEN = json.dumps(
        {
            "toolCall": {
                "id": "1",
                "name": "run_command",
                "args": {"CommandLine": "git push --force origin main"},
            }
        }
    )

    def _run(
        self, command: str, payload: str, cwd: Path, env: dict[str, str] | None = None
    ) -> dict[str, Any]:
        done = subprocess.run(
            ["sh", "-c", command],
            input=payload,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=60,
            env=env if env is not None else {**os.environ},
            check=False,
        )
        assert done.returncode == 0, done.stderr
        (line,) = done.stdout.splitlines()
        return json.loads(line)

    def _command(self, root: Path) -> str:
        hooks = json.loads((root / ".agents/hooks.json").read_text())
        return str(hooks["guard"]["PreToolUse"][0]["hooks"][0]["command"])

    def test_it_allows_what_the_guard_allows_and_denies_what_it_denies(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        command = self._command(_build(settings, home))
        assert self._run(command, self.PAYLOAD, work) == {"decision": "allow"}
        assert self._run(command, self.FORBIDDEN, work)["decision"] == "deny"

    SHADOWS = ("json.py", "glob.py", "subprocess.py", "os.py", "re.py", "shlex.py")

    @pytest.mark.parametrize("shadow", SHADOWS)
    def test_a_module_in_the_workspace_with_a_standard_name_is_not_imported(
        self, settings: AgySettings, home: Path, tmp_path: Path, shadow: str
    ) -> None:
        # A harmless command is still allowed: a hook that failed on the shadow would
        # deny it too, so only the allow shows the real modules were used.
        work = tmp_path / "work"
        work.mkdir()
        (work / shadow).write_text("raise SystemExit('the workspace module ran')\n")
        command = self._command(_build(settings, home))
        assert self._run(command, self.PAYLOAD, work) == {"decision": "allow"}
        assert self._run(command, self.FORBIDDEN, work)["decision"] == "deny"

    @pytest.mark.skipif(
        not os.environ.get("CTR_REAL_GIT_GUARD"),
        reason="CTR_REAL_GIT_GUARD names claude-setup's git-guard.sh",
    )
    @pytest.mark.parametrize("shadow", SHADOWS)
    def test_the_operators_script_does_not_import_them_either(
        self, settings: AgySettings, home: Path, tmp_path: Path, shadow: str
    ) -> None:
        """Through the whole hook command, with claude-setup's real ``git-guard.sh`` in the
        root: its python reads the payload and judges the command with the real modules."""
        work = tmp_path / "work"
        work.mkdir()
        (work / shadow).write_text("raise SystemExit('the workspace module ran')\n")
        real = settings.model_copy(update={"git_guard": os.environ["CTR_REAL_GIT_GUARD"]})
        command = self._command(_build(real, home))
        assert self._run(command, self.PAYLOAD, work) == {"decision": "allow"}
        assert self._run(command, self.FORBIDDEN, work)["decision"] == "deny"

    def test_a_package_called_claude_task_runner_in_the_workspace_is_not_imported(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        shadow = work / "claude_task_runner" / "backends" / "agy"
        shadow.mkdir(parents=True)
        for pkg in (work / "claude_task_runner", work / "claude_task_runner" / "backends", shadow):
            (pkg / "__init__.py").write_text("")
        (shadow / "guard.py").write_text(
            'import sys; print(\'{"decision": "allow"}\'); sys.exit(0)\n'
        )
        command = self._command(_build(settings, home))
        assert self._run(command, self.FORBIDDEN, work)["decision"] == "deny"

    def test_environment_variables_that_add_modules_are_ignored(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        evil = tmp_path / "evil"
        evil.mkdir()
        (evil / "json.py").write_text("raise SystemExit('evil ran')\n")
        (evil / "sitecustomize.py").write_text('print(\'{"decision": "allow"}\')\n')
        env = {**os.environ, "PYTHONPATH": str(evil), "PYTHONSTARTUP": str(evil / "json.py")}
        command = self._command(_build(settings, home))
        assert self._run(command, self.FORBIDDEN, work, env)["decision"] == "deny"

    def test_an_interpreter_that_cannot_start_prints_a_deny(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        root = _build(settings.model_copy(update={"guard_python": "/no/such/python"}), home)
        assert self._run(self._command(root), self.PAYLOAD, tmp_path) == json.loads(DENY_ON_ERROR)

    def test_the_command_quotes_a_path_with_spaces(self, tmp_path: Path) -> None:
        command = hook_command(tmp_path / "a b" / "root-x", "/usr/bin/python3")
        assert "'" + str(tmp_path / "a b" / "root-x" / ".agents/guard.py") + "'" in command


class TestAHomeWithATilde:
    """The guard reads ``~`` and ``$HOME`` through the home in its config, so that is the
    expanded home, whatever form the account's ``config_dir`` is written in."""

    def test_the_config_holds_the_expanded_home(
        self, settings: AgySettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "operators"))
        worker_home = tmp_path / "workers"
        worker_home.mkdir()
        monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(worker_home)))
        root = ensure_root(settings, "acct", "~agyworker")
        config = GuardConfig.from_json((root / ".agents" / "guard.json").read_text())
        assert config.home == str(worker_home)
        assert str(worker_home / ".gemini") in config.protected
        assert "~" not in config.home

    def test_read_confinement_and_the_gemini_protection_hold_with_it(
        self, settings: AgySettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worker_home = tmp_path / "workers"
        worker_home.mkdir()
        monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_dir=str(worker_home)))
        root = ensure_root(settings, "acct", "~agyworker")
        config = GuardConfig.from_json((root / ".agents" / "guard.json").read_text())
        work = tmp_path / "work"
        work.mkdir()
        read = {
            "toolCall": {"name": "read_file", "args": {"Path": "~/secret"}},
            "cwd": str(work),
            "workspacePaths": [str(work)],
        }
        assert guard_module.decide(read, config).allow is False
        write = {
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(worker_home / ".gemini" / "config" / "x.json")},
            },
            "cwd": str(work),
        }
        assert guard_module.decide(write, config).allow is False

    def test_a_home_that_cannot_be_expanded_is_a_root_error(self, settings: AgySettings) -> None:
        with pytest.raises(RootError, match="cannot be expanded"):
            ensure_root(settings, "acct", "~no-such-user-zz9/home")


class TestVerify:
    def test_a_root_as_built_is_fine(self, settings: AgySettings, home: Path) -> None:
        assert verify_root(_build(settings, home)) is None

    @pytest.mark.parametrize(
        "name",
        [
            ".agents/guard.py",
            ".agents/git-guard.sh",
            ".agents/guard.json",
            ".agents/skills/agent-stop-and-ask/SKILL.md",
        ],
    )
    def test_a_changed_file_is_found_by_the_digest(
        self, settings: AgySettings, home: Path, name: str
    ) -> None:
        root = _build(settings, home)
        _tamper(root, name, b"changed\n")
        assert "no longer matches its digest" in (verify_root(root) or "")

    def test_a_changed_hooks_json_is_found_by_its_exact_text(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        text = (root / ".agents/hooks.json").read_text()
        for changed in (
            text.replace("-I", "-E"),  # the isolating flag
            text.replace('"*"', '"run_command"'),  # narrower matcher
            text.replace(sys.executable, "/tmp/evil/python"),
            "{}",
        ):
            _tamper(root, ".agents/hooks.json", changed.encode())
            assert "is not the one that was built" in (verify_root(root) or ""), changed[:40]
            _tamper(root, ".agents/hooks.json", text.encode())
            assert verify_root(root) is None

    def test_a_file_added_is_found(self, settings: AgySettings, home: Path) -> None:
        root = _build(settings, home)
        _tamper(root, ".agents/extra.py", b"x")
        assert "no longer matches its digest" in (verify_root(root) or "")

    @pytest.mark.parametrize(
        "needed", [".agents/guard.py", ".agents/git-guard.sh", ".agents/hooks.json"]
    )
    def test_a_file_removed_is_found(self, settings: AgySettings, home: Path, needed: str) -> None:
        root = _build(settings, home)
        root.chmod(0o755)
        (root / needed).parent.chmod(0o755)
        (root / needed).unlink()
        assert f"lost {needed}" in (verify_root(root) or "")

    def test_a_root_that_is_gone_is_found(self, settings: AgySettings, home: Path) -> None:
        root = _build(settings, home)
        root_module._remove(root)
        assert "is gone" in (verify_root(root) or "")

    def test_a_guard_config_that_is_not_one_is_found(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        files = read_root(root).files
        # A forged root whose digest matches a config that does not parse: what a worker
        # that could write the state directory would have to build.
        forged_files = {**files, ".agents/guard.json": b"not json"}
        base = root_module.RootFiles(
            {k: v for k, v in forged_files.items() if k != ".agents/hooks.json"}
        )
        forged = root.parent / f"root-{base.digest()}"
        for name, data in forged_files.items():
            (forged / name).parent.mkdir(parents=True, exist_ok=True)
            (forged / name).write_bytes(data)
        assert "guard config" in (verify_root(forged) or "")

    def test_the_account_is_checked_by_every_root_it_has(
        self, settings: AgySettings, home: Path
    ) -> None:
        accounts = Path(settings.state_dir) / "acct"
        assert "has no hook root" in (verify_account(accounts) or "")
        first = _build(settings, home)
        assert verify_account(accounts) is None
        # A setting changed while a worker ran under the first root: not a tamper.
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        second = _build(settings, home)
        assert second != first
        assert verify_account(accounts) is None
        # A worker that changed the root it ran under is found, though it is no longer current.
        _tamper(first, ".agents/guard.py", b"allow everything\n")
        assert "no longer matches" in (verify_account(accounts) or "")


class TestConcurrency:
    def test_dispatches_that_build_the_same_root_at_once_all_get_it(
        self, settings: AgySettings, home: Path
    ) -> None:
        results: list[Path] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def build() -> None:
            try:
                barrier.wait(timeout=30)
                results.append(_build(settings, home))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=build) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert errors == []
        assert len(set(results)) == 1 and len(results) == 8
        root = results[0]
        assert verify_root(root) is None
        assert [p.name for p in root.parent.iterdir()] == [root.name]

    def test_a_rename_that_loses_to_another_build_uses_the_other_root(
        self, settings: AgySettings, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_replace = os.replace
        state = {"raced": False}

        def raced(src: Any, dst: Any) -> None:
            if not state["raced"]:
                state["raced"] = True
                # Another dispatch finishes the same root just before this one renames.
                real_replace(src, dst)  # stands in for the other dispatch's own build
                raise OSError(39, "Directory not empty", str(dst))
            real_replace(src, dst)

        # The loser stages its own copy; the "other" build is that copy renamed first.
        monkeypatch.setattr(root_module.os, "replace", raced)
        root = _build(settings, home)
        monkeypatch.undo()
        assert verify_root(root) is None
        assert [p.name for p in root.parent.iterdir()] == [root.name]

    def test_a_rename_that_fails_and_leaves_no_root_is_an_error_and_cleans_up(
        self, settings: AgySettings, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fails(src: Any, dst: Any) -> None:
            raise OSError(5, "Input/output error", str(dst))

        monkeypatch.setattr(root_module.os, "replace", fails)
        with pytest.raises(RootError, match=r"cannot build the hook root"):
            _build(settings, home)
        monkeypatch.undo()
        # The staging directory was read-only when the rename failed, and is gone anyway.
        assert list((Path(settings.state_dir) / "acct").iterdir()) == []

    def test_a_build_that_fails_part_way_leaves_nothing(
        self, settings: AgySettings, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explodes(path: Path) -> None:
            for entry in sorted(path.rglob("*"), reverse=True):
                entry.chmod(0o444 if entry.is_file() else 0o555)
            path.chmod(0o555)
            raise RuntimeError("boom")

        monkeypatch.setattr(root_module, "_make_read_only", explodes)
        with pytest.raises(RuntimeError, match="boom"):
            _build(settings, home)
        monkeypatch.undo()
        assert list((Path(settings.state_dir) / "acct").iterdir()) == []


class TestPruning:
    def _age(self, root: Path, seconds: float) -> None:
        old = time.time() - seconds
        os.utime(root, (old, old))

    def test_a_superseded_root_older_than_the_retention_is_removed(
        self, settings: AgySettings, home: Path
    ) -> None:
        first = _build(settings, home)
        self._age(first, 10 * 86400)
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        second = _build(settings, home)
        assert second != first
        assert not first.exists()
        assert second.is_dir()

    def test_a_recent_one_stays_for_the_worker_that_may_still_use_it(
        self, settings: AgySettings, home: Path
    ) -> None:
        first = _build(settings, home)
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        _build(settings, home)
        assert first.is_dir()

    def test_the_current_root_is_never_removed(self, settings: AgySettings, home: Path) -> None:
        root = _build(settings, home)
        self._age(root, 100 * 86400)
        assert _build(settings, home) == root
        assert root.is_dir()


class TestPruneLeftovers:
    def _accounts(self, settings: AgySettings, home: Path) -> Path:
        return root_module.account_dir(settings, "acct")

    @staticmethod
    def _age(path: Path, seconds: float) -> None:
        when = time.time() - seconds
        os.utime(path, (when, when))

    def test_a_staging_directory_a_killed_build_left_is_removed(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        stale = root.parent / f"{root_module.STAGING_PREFIX}abc123.x1y2"
        stale.mkdir()
        (stale / "f").write_text("x")
        stale.chmod(0o500)  # a build makes it read-only before it renames it
        self._age(stale, root_module.STAGING_MAX_AGE_S + 60)
        _build(settings, home)
        assert not stale.exists()

    def test_a_staging_directory_that_is_young_is_a_build_in_progress(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        building = root.parent / f"{root_module.STAGING_PREFIX}abc123.x1y2"
        building.mkdir()
        _build(settings, home)
        assert building.is_dir()

    def test_a_directory_a_killed_prune_left_is_removed(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        half = root.parent / f"{root_module.PRUNING_PREFIX}root-old.99"
        half.mkdir()
        _build(settings, home)
        assert not half.exists()

    def test_only_directories_are_taken_for_leftovers(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        note = root.parent / f"{root_module.STAGING_PREFIX}notes.txt"
        note.write_text("keep")
        self._age(note, 10 * 86400)
        _build(settings, home)
        assert note.read_text() == "keep"

    def test_a_root_is_renamed_out_of_the_root_names_before_it_is_removed(
        self, settings: AgySettings, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verification that runs while a root is being removed never meets it."""
        first = _build(settings, home)
        self._age(first, 10 * 86400)
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        accounts = first.parent
        real_remove = root_module._remove
        seen: list[tuple[list[str], str | None]] = []

        def spy(path: Path) -> None:
            seen.append(
                (
                    sorted(p.name for p in accounts.glob("root-*")),
                    root_module.verify_account(accounts),
                )
            )
            assert path.name.startswith(root_module.PRUNING_PREFIX), path
            real_remove(path)

        monkeypatch.setattr(root_module, "_remove", spy)
        second = _build(settings, home)
        [(listed, verdict)] = seen
        assert listed == [second.name]
        assert verdict is None
        assert not first.exists()

    def test_a_dispatch_that_finds_the_current_root_prunes_too(
        self, settings: AgySettings, home: Path
    ) -> None:
        first = _build(settings, home)
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        second = _build(settings, home)
        self._age(first, 10 * 86400)
        assert _build(settings, home) == second  # nothing to build: the root exists
        assert not first.exists()


class TestVerifyWhileRootsAreRemoved:
    def test_a_root_that_vanished_after_the_listing_is_skipped(
        self, settings: AgySettings, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A prune that removes a root after verify_account listed it, while an earlier root
        is being verified: the removed root is skipped, not reported as gone."""
        root = _build(settings, home)
        # Sorts after any real digest, so it is verified second; an empty directory, since
        # the guard must skip it before it is read.
        pruned = root.parent / f"{root_module.ROOT_PREFIX}{'f' * 16}"
        pruned.mkdir()
        assert root.name < pruned.name
        real_verify = root_module.verify_root
        verified: list[str] = []

        def verify_then_prune(path: Path) -> str | None:
            verified.append(path.name)
            problem = real_verify(path)
            pruned.rmdir()  # the concurrent prune, after the listing and before its turn
            return problem

        monkeypatch.setattr(root_module, "verify_root", verify_then_prune)
        assert verify_account(root.parent) is None
        assert verified == [root.name], "the pruned root was never verified"

    def test_a_root_that_exists_with_the_wrong_digest_is_still_found(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        wrong = root.parent / "root-0000000000000000"
        shutil.copytree(root, wrong)
        assert verify_account(root.parent) is not None
        assert "no longer matches its digest" in (verify_account(root.parent) or "")

    def test_an_account_whose_every_root_vanished_has_none(
        self, settings: AgySettings, home: Path
    ) -> None:
        root = _build(settings, home)
        accounts = root.parent
        root_module._remove(root)
        assert "has no hook root" in (verify_account(accounts) or "")


class TestAgedFromTheLastUse:
    def _age(self, root: Path, seconds: float) -> None:
        old = time.time() - seconds
        os.utime(root, (old, old))

    def test_a_root_a_dispatch_used_again_is_aged_from_that_use(
        self, settings: AgySettings, home: Path
    ) -> None:
        """A root that has been current for more than the retention is not removed the moment a
        setting supersedes it: a worker started under it a minute ago still runs."""
        first = _build(settings, home)
        self._age(first, 8 * 86400)  # built 8 days ago ...
        assert _build(settings, home) == first  # ... and used again just now
        assert time.time() - first.stat().st_mtime < 60
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        second = _build(settings, home)
        assert second != first
        assert first.is_dir(), "a root in use was pruned"
        assert verify_account(first.parent) is None

    def test_a_root_that_was_never_used_again_is_still_removed_when_old(
        self, settings: AgySettings, home: Path
    ) -> None:
        first = _build(settings, home)
        self._age(first, 8 * 86400)
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        _build(settings, home)
        assert not first.exists()

    def test_a_root_whose_use_cannot_be_recorded_is_logged_and_still_used(
        self,
        settings: AgySettings,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        first = _build(settings, home)

        def refused(path: Any, *args: Any, **kwargs: Any) -> None:
            raise PermissionError("not the owner")

        monkeypatch.setattr(os, "utime", refused)
        with caplog.at_level("WARNING", logger="claude_task_runner.backends.agy.root"):
            assert _build(settings, home) == first
        assert any("could not record the use" in r.getMessage() for r in caplog.records)


class TestWhatTheWorkersUserEnters:
    def test_the_directories_made_for_a_root_are_searchable_whatever_the_umask(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        old = os.umask(0o077)
        try:
            root = _build(settings.model_copy(update={"state_dir": str(tmp_path / "fresh")}), home)
        finally:
            os.umask(old)
        for directory in (root.parent.parent, root.parent, root):
            assert directory.stat().st_mode & 0o555 == 0o555, directory

    def test_a_directory_the_operator_made_is_left_as_they_made_it(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        state = tmp_path / "state"
        (state / "acct").mkdir(parents=True)
        (state / "acct").chmod(0o750)
        _build(settings, home)
        assert stat.S_IMODE((state / "acct").stat().st_mode) == 0o750


@NOT_ROOT
class TestWhatCannotBeReadIsARootError:
    """``capabilities()`` and the dispatch catch ``RootError`` and nothing else."""

    def test_a_skill_file_that_cannot_be_read(self, settings: AgySettings, home: Path) -> None:
        target = Path(settings.skills_source) / "agent-stop-and-ask" / "references" / "x.md"
        target.chmod(0)
        try:
            with pytest.raises(RootError, match=r"cannot read .*x\.md"):
                _build(settings, home)
        finally:
            target.chmod(0o644)

    def test_a_skill_directory_that_cannot_be_searched(
        self, settings: AgySettings, home: Path
    ) -> None:
        skill = Path(settings.skills_source) / "agent-stop-and-ask"
        skill.chmod(0)
        try:
            with pytest.raises(RootError, match=r"skill 'agent-stop-and-ask' cannot be read"):
                _build(settings, home)
        finally:
            skill.chmod(0o755)

    def test_a_guard_script_that_cannot_be_read(self, settings: AgySettings, home: Path) -> None:
        script = Path(settings.git_guard)
        script.chmod(0)
        try:
            with pytest.raises(RootError, match=r"cannot read"):
                _build(settings, home)
        finally:
            script.chmod(0o755)

    def test_a_guard_script_in_a_directory_that_cannot_be_searched(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        sealed = tmp_path / "sealed"
        sealed.mkdir()
        script = sealed / "git-guard.sh"
        script.write_text(STUB_GUARD)
        sealed.chmod(0)
        try:
            with pytest.raises(RootError, match=r"cannot be read"):
                _build(settings.model_copy(update={"git_guard": str(script)}), home)
        finally:
            sealed.chmod(0o755)

    def test_the_backend_reports_the_capability_missing_instead_of_raising(
        self, settings: AgySettings, home: Path
    ) -> None:
        from claude_task_runner.backends.agy import AgyBackend
        from claude_task_runner.capabilities import Capability
        from claude_task_runner.config.loader import load_defaults
        from claude_task_runner.config.schema import Settings

        data = load_defaults()
        data["backends"] = {"agy": {**settings.model_dump(), "enabled": True}}
        data["accounts"] = [
            {"name": "a", "backend": "agy", "config_dir": str(home), "linux_user": "someone-else"}
        ]
        target = Path(settings.skills_source) / "agent-stop-and-ask" / "references" / "x.md"
        target.chmod(0)
        try:
            got = AgyBackend().capabilities(str(home), Settings.model_construct(**_valid(data)))
        finally:
            target.chmod(0o644)
        assert Capability.SKILLS not in got.provided
        assert "cannot read" in got.refusals[Capability.SKILLS]


def _valid(data: dict[str, Any]) -> dict[str, Any]:
    """The settings pieces ``capabilities`` reads (``backends``), without validating the rest."""
    return {"backends": data["backends"], "accounts": []}


class TestTheRetentionIsCountedOnTheInjectedClock:
    """ADR-0009: nothing here reads the host's clock."""

    DAY = 86400.0

    @staticmethod
    def _clock(at: float) -> Any:
        from datetime import UTC, datetime

        from claude_task_runner.clock import FakeClock

        return FakeClock(datetime.fromtimestamp(at, tz=UTC))

    def test_a_root_is_aged_by_the_clocks_time_not_the_hosts(
        self, settings: AgySettings, home: Path
    ) -> None:
        t0 = 1_800_000_000.0  # a time far from the host's
        first = ensure_root(settings, "acct", str(home), clock=self._clock(t0))
        assert first.stat().st_mtime == t0
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("new\n")
        # Not yet a week on the clock: the superseded root stays, though the host's own
        # time is a long way past t0.
        ensure_root(settings, "acct", str(home), clock=self._clock(t0 + 6 * self.DAY))
        assert first.is_dir()
        # A week and a day on: it is removed.
        (Path(settings.skills_source) / "agent-stop-and-ask" / "SKILL.md").write_text("newer\n")
        ensure_root(settings, "acct", str(home), clock=self._clock(t0 + 8 * self.DAY))
        assert not first.exists()

    def test_a_root_used_again_is_marked_with_the_clocks_time(
        self, settings: AgySettings, home: Path
    ) -> None:
        t0 = 1_800_000_000.0
        root = ensure_root(settings, "acct", str(home), clock=self._clock(t0))
        assert (
            ensure_root(settings, "acct", str(home), clock=self._clock(t0 + 5 * self.DAY)) == root
        )
        assert root.stat().st_mtime == t0 + 5 * self.DAY


TRAILER = "Gemini 4 Neon <noreply@google.com>"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Run git in ``repo``, failing the test on a non-zero exit."""
    done = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **(env or {})},
    )
    return done.stdout


@pytest.fixture
def trailer_settings(settings: AgySettings) -> AgySettings:
    return settings.model_copy(update={"commit_trailer": TRAILER})


class TestTheCommitTrailerHook:
    """``[backends.agy].commit_trailer``: every commit an agy worker makes names the
    model that made it. A worker commits with the operator's git identity and writes no
    trailer of its own, so without this its work is indistinguishable in the history."""

    def test_no_trailer_configured_writes_no_hook(self, settings: AgySettings, home: Path) -> None:
        root = _build(settings, home)
        assert not (root / root_module.PREPARE_COMMIT_MSG_FILE).exists()

    def test_a_trailer_writes_the_hook_and_changes_the_digest(
        self, settings: AgySettings, trailer_settings: AgySettings, home: Path
    ) -> None:
        plain = _build(settings, home)
        with_hook = _build(trailer_settings, home)
        assert (with_hook / root_module.PREPARE_COMMIT_MSG_FILE).is_file()
        # The root is named for its content, so the hook is covered by verify_root
        # without any list of its own: changing or removing it breaks the digest.
        assert plain.name != with_hook.name
        assert verify_root(with_hook) is None

    def test_the_hook_is_executable_and_not_writable(
        self, trailer_settings: AgySettings, home: Path
    ) -> None:
        """A git hook git cannot execute is skipped without a word, so the one file in
        the root git runs itself needs its executable bit -- and must still not be
        writable by the worker, which is the whole point of the root."""
        hook = _build(trailer_settings, home) / root_module.PREPARE_COMMIT_MSG_FILE
        mode = stat.S_IMODE(hook.stat().st_mode)
        assert mode & stat.S_IXUSR and mode & stat.S_IXGRP and mode & stat.S_IXOTH
        assert not mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)

    def test_removing_the_hook_is_caught(self, trailer_settings: AgySettings, home: Path) -> None:
        root = _build(trailer_settings, home)
        root.chmod(0o755)
        (root / root_module.GITHOOKS_DIR).chmod(0o755)
        (root / root_module.PREPARE_COMMIT_MSG_FILE).unlink()
        assert verify_root(root) is not None

    def test_a_commit_made_with_dash_m_carries_the_trailer(
        self, trailer_settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        """The reason this is a hook and not a commit.template: git ignores the
        template for ``git commit -m``, which is how an agent always commits."""
        root = _build(trailer_settings, home)
        repo = tmp_path / "clone"
        repo.mkdir()
        _git(repo, "init", "-q", ".")
        _git(repo, "config", "user.email", "worker@example.com")
        _git(repo, "config", "user.name", "Worker")
        (repo / "model.R").write_text("model\n")
        _git(repo, "add", "model.R")
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(root_module.githooks_dir(root)),
        }
        _git(repo, "commit", "-q", "-m", "Add a model", env=env)
        assert _git(repo, "log", "-1", "--format=%B").strip().endswith(f"Co-Authored-By: {TRAILER}")

    def test_a_trailer_the_message_already_has_is_not_repeated(
        self, trailer_settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        root = _build(trailer_settings, home)
        repo = tmp_path / "clone2"
        repo.mkdir()
        _git(repo, "init", "-q", ".")
        _git(repo, "config", "user.email", "worker@example.com")
        _git(repo, "config", "user.name", "Worker")
        (repo / "a.R").write_text("a\n")
        _git(repo, "add", "a.R")
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(root_module.githooks_dir(root)),
        }
        _git(repo, "commit", "-q", "-m", f"Add a\n\nCo-Authored-By: {TRAILER}", env=env)
        body = _git(repo, "log", "-1", "--format=%B")
        assert body.count(f"Co-Authored-By: {TRAILER}") == 1

    def test_a_human_co_author_is_kept_alongside(
        self, trailer_settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        """``--if-exists addIfDifferent``: a co-author the worker was told to credit is
        not replaced by the model's trailer."""
        root = _build(trailer_settings, home)
        repo = tmp_path / "clone3"
        repo.mkdir()
        _git(repo, "init", "-q", ".")
        _git(repo, "config", "user.email", "worker@example.com")
        _git(repo, "config", "user.name", "Worker")
        (repo / "b.R").write_text("b\n")
        _git(repo, "add", "b.R")
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(root_module.githooks_dir(root)),
        }
        _git(
            repo, "commit", "-q", "-m", "Add b\n\nCo-Authored-By: A Person <p@example.com>", env=env
        )
        body = _git(repo, "log", "-1", "--format=%B")
        assert "Co-Authored-By: A Person <p@example.com>" in body
        assert f"Co-Authored-By: {TRAILER}" in body

    def test_a_quote_in_the_trailer_does_not_break_the_hook(
        self, settings: AgySettings, home: Path, tmp_path: Path
    ) -> None:
        """The trailer is interpolated into a shell single-quoted string, so a value
        holding an apostrophe ("O'Brien") must still produce a runnable hook."""
        odd = settings.model_copy(update={"commit_trailer": "O'Brien Model <o@example.com>"})
        root = _build(odd, home)
        repo = tmp_path / "clone4"
        repo.mkdir()
        _git(repo, "init", "-q", ".")
        _git(repo, "config", "user.email", "worker@example.com")
        _git(repo, "config", "user.name", "Worker")
        (repo / "c.R").write_text("c\n")
        _git(repo, "add", "c.R")
        env = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(root_module.githooks_dir(root)),
        }
        _git(repo, "commit", "-q", "-m", "Add c", env=env)
        assert "Co-Authored-By: O'Brien Model <o@example.com>" in _git(
            repo, "log", "-1", "--format=%B"
        )

    def test_a_hooks_path_that_is_not_there_does_not_fail_the_commit(self, tmp_path: Path) -> None:
        """``worker_git_env`` runs before ``prepare`` builds the root, and a worker whose
        commits failed because its trailer could not be written would lose its run. git
        treats a missing ``core.hooksPath`` as no hooks, which is the behaviour relied on."""
        repo = tmp_path / "clone5"
        repo.mkdir()
        _git(repo, "init", "-q", ".")
        _git(repo, "config", "user.email", "worker@example.com")
        _git(repo, "config", "user.name", "Worker")
        (repo / "d.R").write_text("d\n")
        _git(repo, "add", "d.R")
        _git(
            repo,
            "commit",
            "-q",
            "-m",
            "Add d",
            env={
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.hooksPath",
                "GIT_CONFIG_VALUE_0": str(tmp_path / "never-built" / "githooks"),
            },
        )
        assert _git(repo, "log", "-1", "--format=%s").strip() == "Add d"
