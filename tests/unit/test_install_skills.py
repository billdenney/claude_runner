"""Tests for cli.install_skills_cmd — installs skills into ~/.claude/skills/."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from claude_task_runner.cli.install_skills_cmd import (
    SKILL_NAMES,
    _packaged_skill_dir,
    app,
)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``Path.home()`` so we never touch the real ~/.claude/."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


class TestPackagedSkillDir:
    def test_resolves_each_skill(self) -> None:
        for name in SKILL_NAMES:
            path = _packaged_skill_dir(name)
            assert path.exists()
            assert (path / "SKILL.md").exists()


class TestPackagedSkillsNameNoUsersHome:
    """The installer copies a skill as it is, so a path in its text is read by every user."""

    HOME_PREFIXES = ("/home/", "/Users/", "/root/", "C:\\Users")

    def test_no_packaged_skill_file_names_a_users_home(self) -> None:
        offenders: list[str] = []
        files = 0
        for name in SKILL_NAMES:
            for path in sorted(_packaged_skill_dir(name).rglob("*")):
                if not path.is_file() or path.suffix == ".pyc":
                    continue
                files += 1
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if any(prefix in line for prefix in self.HOME_PREFIXES):
                        offenders.append(f"{name}/{path.name}:{number}: {line.strip()[:80]}")
        assert files >= len(SKILL_NAMES)  # the walk found the skills' files
        assert offenders == [], (
            "a skill's text must name its directory as ${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/..."
        )

    def test_the_helper_scripts_are_named_relative_to_the_config_dir(self) -> None:
        for name, helper in (
            ("runner-status", "snapshot.sh"),
            ("runner-answer-sidecar", "fetch_all.sh"),
        ):
            text = (_packaged_skill_dir(name) / "SKILL.md").read_text(encoding="utf-8")
            assert f'"${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}/skills/{name}/{helper}"' in text


class TestInstall:
    def test_default_yes_installs_all(self, runner: CliRunner, isolated_home: Path) -> None:
        result = runner.invoke(app, ["--yes"])
        assert result.exit_code == 0, result.stdout
        for name in SKILL_NAMES:
            installed = isolated_home / ".claude" / "skills" / name
            assert installed.exists() or installed.is_symlink()
            # SKILL.md must be reachable through whichever mode was used.
            assert (installed / "SKILL.md").is_file() or (
                installed / "SKILL.md"
            ).resolve().is_file()

    def test_copy_mode(self, runner: CliRunner, isolated_home: Path) -> None:
        result = runner.invoke(app, ["--yes", "--copy"])
        assert result.exit_code == 0, result.stdout
        for name in SKILL_NAMES:
            installed = isolated_home / ".claude" / "skills" / name
            # Copy mode produces a real directory, never a symlink.
            assert installed.is_dir()
            assert not installed.is_symlink()

    def test_existing_without_overwrite_skips(self, runner: CliRunner, isolated_home: Path) -> None:
        # Pre-populate with an installed skill: it has a SKILL.md. (One
        # without is incomplete and needs --overwrite; see
        # test_install_skills_cmd.py.)
        target = isolated_home / ".claude" / "skills" / SKILL_NAMES[0]
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("# preexisting\n")
        (target / "marker").write_text("preexisting")

        result = runner.invoke(app, ["--yes"])
        assert result.exit_code == 0, result.stdout
        # Marker survived because we skipped this skill.
        assert (target / "marker").read_text() == "preexisting"

    def test_overwrite_replaces(self, runner: CliRunner, isolated_home: Path) -> None:
        target = isolated_home / ".claude" / "skills" / SKILL_NAMES[0]
        target.mkdir(parents=True)
        (target / "marker").write_text("preexisting")

        result = runner.invoke(app, ["--yes", "--overwrite", "--copy"])
        assert result.exit_code == 0, result.stdout
        # Marker is gone (directory was replaced).
        assert not (target / "marker").exists()
        assert (target / "SKILL.md").is_file()


class TestUninstall:
    def test_removes_installed(self, runner: CliRunner, isolated_home: Path) -> None:
        runner.invoke(app, ["--yes", "--copy"])
        for name in SKILL_NAMES:
            assert (isolated_home / ".claude" / "skills" / name).exists()
        result = runner.invoke(app, ["uninstall", "--yes"])
        assert result.exit_code == 0, result.stdout
        for name in SKILL_NAMES:
            assert not (isolated_home / ".claude" / "skills" / name).exists()

    def test_uninstall_no_op_when_absent(self, runner: CliRunner, isolated_home: Path) -> None:
        result = runner.invoke(app, ["uninstall", "--yes"])
        assert result.exit_code == 0
        assert "No task-runner skills" in result.stdout


class TestList:
    def test_lists_status(self, runner: CliRunner, isolated_home: Path) -> None:
        runner.invoke(app, ["--yes", "--copy"])
        result = runner.invoke(app, ["list"])
        assert result.exit_code == 0
        for name in SKILL_NAMES:
            assert name in result.stdout
