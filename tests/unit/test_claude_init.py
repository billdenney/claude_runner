"""Tests for ``claude_task_runner.claude_init.ensure_initialized``."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from claude_task_runner.claude_init import FULLSCREEN_UPSELL_LIMIT, ensure_initialized

from ._digit_limit import PAST_DIGIT_LIMIT


def _write_claude_json(config_dir: Path, payload: dict[str, object]) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    f = config_dir / ".claude.json"
    f.write_text(json.dumps(payload, indent=2))
    os.chmod(f, 0o600)
    return f


class TestEnsureInitializedFlagFlips:
    def test_writes_every_key_on_fresh_file(self, tmp_path: Path) -> None:
        cfg = tmp_path / "fresh-config"
        _write_claude_json(cfg, {"numStartups": 1})
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(cfg, trust)

        assert changed is True
        data = json.loads((cfg / ".claude.json").read_text())
        assert data["hasCompletedOnboarding"] is True
        assert data["projects"][str(trust.resolve())]["hasTrustDialogAccepted"] is True
        assert data["fullscreenUpsellSeenCount"] == 3

    def test_preserves_unrelated_keys(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        original = {
            "numStartups": 4186,
            "installMethod": "native",
            "tipsHistory": {"new-user-warmup": 1, "plan-mode": 42},
            "oauthAccount": {"id": "abc"},
        }
        _write_claude_json(cfg, original)
        trust = tmp_path / "workspace"
        trust.mkdir()

        ensure_initialized(cfg, trust)

        data = json.loads((cfg / ".claude.json").read_text())
        for k, v in original.items():
            assert data[k] == v

    def test_idempotent_no_second_write(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        _write_claude_json(cfg, {})
        trust = tmp_path / "workspace"
        trust.mkdir()

        first = ensure_initialized(cfg, trust)
        mtime1 = (cfg / ".claude.json").stat().st_mtime_ns
        second = ensure_initialized(cfg, trust)
        mtime2 = (cfg / ".claude.json").stat().st_mtime_ns

        assert first is True
        assert second is False
        assert mtime1 == mtime2

    def test_adds_new_trust_dir_without_clobbering_existing(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        d1 = tmp_path / "ws1"
        d2 = tmp_path / "ws2"
        d1.mkdir()
        d2.mkdir()
        _write_claude_json(cfg, {})

        ensure_initialized(cfg, d1)
        ensure_initialized(cfg, d2)

        data = json.loads((cfg / ".claude.json").read_text())
        assert data["projects"][str(d1.resolve())]["hasTrustDialogAccepted"] is True
        assert data["projects"][str(d2.resolve())]["hasTrustDialogAccepted"] is True

    def test_resolves_trust_dir_to_canonical_absolute(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not supported on this filesystem")
        _write_claude_json(cfg, {})

        ensure_initialized(cfg, link)

        data = json.loads((cfg / ".claude.json").read_text())
        # The canonical path (real, not link) is the projects[] key.
        assert str(real.resolve()) in data["projects"]
        assert str(link) not in data["projects"]


class TestFullscreenUpsellCount:
    """``fullscreenUpsellSeenCount`` is raised to the limit, never lowered."""

    def _ready(self, tmp_path: Path, seen: object) -> tuple[Path, Path]:
        cfg = tmp_path / "cfg"
        trust = tmp_path / "workspace"
        trust.mkdir()
        _write_claude_json(
            cfg,
            {
                "hasCompletedOnboarding": True,
                "projects": {str(trust.resolve()): {"hasTrustDialogAccepted": True}},
                "fullscreenUpsellSeenCount": seen,
            },
        )
        return cfg, trust

    def test_limit_matches_the_cli(self) -> None:
        assert FULLSCREEN_UPSELL_LIMIT == 3

    @pytest.mark.parametrize("seen", [0, 2, True, "3", "5", None, 2.5, 5.0])
    def test_below_limit_or_not_a_count_is_set_to_the_limit(
        self, tmp_path: Path, seen: object
    ) -> None:
        cfg, trust = self._ready(tmp_path, seen)

        changed = ensure_initialized(cfg, trust)

        assert changed is True
        data = json.loads((cfg / ".claude.json").read_text())
        assert data["fullscreenUpsellSeenCount"] == 3
        assert type(data["fullscreenUpsellSeenCount"]) is int

    @pytest.mark.parametrize("seen", [3, 7])
    def test_at_or_above_limit_is_left_alone(self, tmp_path: Path, seen: int) -> None:
        cfg, trust = self._ready(tmp_path, seen)
        before = (cfg / ".claude.json").read_bytes()

        changed = ensure_initialized(cfg, trust)

        assert changed is False
        assert (cfg / ".claude.json").read_bytes() == before


class TestEnsureInitializedNoOps:
    def test_missing_claude_json_is_noop(self, tmp_path: Path) -> None:
        cfg = tmp_path / "fresh-no-claude-json"
        cfg.mkdir()
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(cfg, trust)

        assert changed is False
        assert not (cfg / ".claude.json").exists()

    def test_malformed_json_is_noop(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        (cfg / ".claude.json").write_text("{not-json")
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(cfg, trust)

        assert changed is False
        assert (cfg / ".claude.json").read_text() == "{not-json"

    @pytest.mark.parametrize(
        "content",
        [f'{{"n": {PAST_DIGIT_LIMIT}}}'.encode(), b"\xff{}"],
        ids=["int-past-digit-limit", "not-utf8"],
    )
    def test_json_that_raises_a_bare_value_error_is_noop(
        self, tmp_path: Path, content: bytes
    ) -> None:
        """json raises these as bare ValueErrors, not JSONDecodeError."""
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        (cfg / ".claude.json").write_bytes(content)
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(cfg, trust)

        assert changed is False
        assert (cfg / ".claude.json").read_bytes() == content

    def test_non_dict_root_is_noop(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        cfg.mkdir()
        (cfg / ".claude.json").write_text("[1, 2, 3]")
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(cfg, trust)

        assert changed is False

    def test_non_dict_projects_is_noop(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        _write_claude_json(cfg, {"projects": "not-a-dict"})
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(cfg, trust)

        assert changed is False

    def test_non_dict_existing_project_entry_is_noop(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        trust = tmp_path / "workspace"
        trust.mkdir()
        # Existing entry for trust_dir is the wrong shape — bail out
        # rather than clobber.
        _write_claude_json(cfg, {"projects": {str(trust.resolve()): "wrong"}})

        changed = ensure_initialized(cfg, trust)

        assert changed is False


class TestEnsureInitializedConfigDirResolution:
    def test_empty_string_falls_back_to_home_claude(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_home = tmp_path / "home"
        cfg = fake_home / ".claude"
        _write_claude_json(cfg, {})
        monkeypatch.setenv("HOME", str(fake_home))
        # On Linux, Path.home() honors $HOME.
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized("", trust)

        assert changed is True
        data = json.loads((cfg / ".claude.json").read_text())
        assert data["hasCompletedOnboarding"] is True

    def test_none_falls_back_to_home_claude(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_home = tmp_path / "home"
        cfg = fake_home / ".claude"
        _write_claude_json(cfg, {})
        monkeypatch.setenv("HOME", str(fake_home))
        trust = tmp_path / "workspace"
        trust.mkdir()

        changed = ensure_initialized(None, trust)

        assert changed is True


class TestEnsureInitializedAtomicity:
    def test_uses_atomic_replace(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        _write_claude_json(cfg, {})
        trust = tmp_path / "workspace"
        trust.mkdir()

        ensure_initialized(cfg, trust)

        # No leftover .tmp file from the atomic rename.
        siblings = sorted(p.name for p in cfg.iterdir())
        assert siblings == [".claude.json"]

    def test_keeps_mode_0600(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        _write_claude_json(cfg, {})
        trust = tmp_path / "workspace"
        trust.mkdir()

        ensure_initialized(cfg, trust)

        mode = (cfg / ".claude.json").stat().st_mode & 0o777
        assert mode == 0o600, f"expected 0o600, got {oct(mode)}"

    def test_write_failure_returns_false_and_cleans_tmp(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg = tmp_path / "cfg"
        _write_claude_json(cfg, {})
        trust = tmp_path / "workspace"
        trust.mkdir()
        before_bytes = (cfg / ".claude.json").read_bytes()

        # Simulate disk-failure mid-write. Patch Path.write_text to raise
        # OSError for the tmp file specifically; reads from the original
        # file still succeed.
        from claude_task_runner import claude_init as _ci

        real_write_text = Path.write_text

        def boom(self: Path, *args: object, **kwargs: object) -> int:
            if self.name.endswith(".claude.json.tmp"):
                raise OSError(28, "No space left on device")
            return real_write_text(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "write_text", boom)

        changed = _ci.ensure_initialized(cfg, trust)

        assert changed is False
        # Original file is intact.
        assert (cfg / ".claude.json").read_bytes() == before_bytes
        # No leftover .tmp.
        assert not (cfg / ".claude.json.tmp").exists()

    def test_already_set_does_not_touch_disk(self, tmp_path: Path) -> None:
        cfg = tmp_path / "cfg"
        trust = tmp_path / "workspace"
        trust.mkdir()
        _write_claude_json(
            cfg,
            {
                "hasCompletedOnboarding": True,
                "projects": {str(trust.resolve()): {"hasTrustDialogAccepted": True}},
                "fullscreenUpsellSeenCount": 3,
            },
        )
        before = (cfg / ".claude.json").stat().st_mtime_ns

        changed = ensure_initialized(cfg, trust)

        after = (cfg / ".claude.json").stat().st_mtime_ns
        assert changed is False
        assert before == after


# Silence pyflakes for the `stat` import (used for symbolic mode constants
# in earlier drafts; left in case future tests need it).
_ = stat.S_IRUSR


class TestAnotherUsersFileIsPreparedAsThatUser:
    """``.claude.json`` of an account that runs as another user is theirs: read and replaced
    through ``sudo`` (here, the same scripts run in place), never written as the supervisor."""

    @pytest.fixture
    def trust(self, tmp_path: Path) -> Path:
        path = tmp_path / "workspace"
        path.mkdir()
        return path

    def test_the_file_is_read_and_replaced_through_the_users_shell(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ._fake_sudo import install

        fake = install(monkeypatch)
        cfg = tmp_path / "bobs-claude"
        file = _write_claude_json(cfg, {"numStartups": 7})
        assert ensure_initialized(str(cfg), trust, "bob") is True
        data = json.loads(file.read_text())
        assert data["numStartups"] == 7
        assert data["hasCompletedOnboarding"] is True
        assert data["projects"][str(trust.resolve())]["hasTrustDialogAccepted"] is True
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        assert [(user, argv[:2], home) for user, argv, home in fake.calls] == [
            ("bob", ["sh", "-c"], True),
            ("bob", ["sh", "-c"], True),
        ]
        assert list(cfg.glob("*.tmp")) == []

    def test_a_file_that_needs_no_change_is_not_written(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ._fake_sudo import install

        cfg = tmp_path / "bobs-claude"
        ensure_initialized(str(cfg), trust, None)  # no file: nothing yet
        _write_claude_json(cfg, {})
        install(monkeypatch)
        assert ensure_initialized(str(cfg), trust, "bob") is True
        fake = install(monkeypatch)
        assert ensure_initialized(str(cfg), trust, "bob") is False
        assert len(fake.calls) == 1  # read only

    def test_a_file_that_is_not_there_is_left_for_claude_to_make(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ._fake_sudo import install

        fake = install(monkeypatch)
        assert ensure_initialized(str(tmp_path / "none"), trust, "bob") is False
        assert len(fake.calls) == 1

    @pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"projects": []}'])
    def test_a_file_of_another_shape_is_left_alone(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch, content: str
    ) -> None:
        from ._fake_sudo import install

        cfg = tmp_path / "bobs-claude"
        cfg.mkdir()
        (cfg / ".claude.json").write_text(content)
        fake = install(monkeypatch)
        assert ensure_initialized(str(cfg), trust, "bob") is False
        assert (cfg / ".claude.json").read_text() == content
        assert len(fake.calls) == 1

    def test_a_sudo_that_refuses_is_an_error_not_a_silent_skip(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.claude_init import ClaudeInitError

        from ._fake_sudo import install

        cfg = tmp_path / "bobs-claude"
        _write_claude_json(cfg, {})
        install(monkeypatch, refuse=True)
        with pytest.raises(ClaudeInitError, match=r"cannot read .* as 'bob'"):
            ensure_initialized(str(cfg), trust, "bob")

    def test_a_write_that_fails_is_an_error(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        from claude_task_runner.claude_init import ClaudeInitError

        from ._fake_sudo import install

        cfg = tmp_path / "bobs-claude"
        file = _write_claude_json(cfg, {})
        fake = install(monkeypatch)
        real = fake.__call__

        def fail_the_write(user: str, argv: list[str], **kw: object) -> object:
            if kw.get("input") is not None:
                return subprocess.CompletedProcess(argv, 1, "", "mv: Permission denied")
            return real(user, argv, **kw)  # type: ignore[arg-type]

        monkeypatch.setattr("claude_task_runner.claude_init.run_as_user", fail_the_write)
        with pytest.raises(ClaudeInitError, match=r"cannot write .* \(exit 1\): mv: Permission"):
            ensure_initialized(str(cfg), trust, "bob")
        assert json.loads(file.read_text()) == {}

    def test_a_user_that_cannot_be_reached_is_an_error(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from claude_task_runner.as_user import AsUserError
        from claude_task_runner.claude_init import ClaudeInitError

        from ._fake_sudo import install

        cfg = tmp_path / "bobs-claude"
        _write_claude_json(cfg, {})
        install(monkeypatch)

        def no_sudo(*a: object, **k: object) -> object:
            raise AsUserError("sudo not on PATH")

        monkeypatch.setattr("claude_task_runner.claude_init.run_as_user", no_sudo)
        with pytest.raises(ClaudeInitError, match=r"sudo not on PATH"):
            ensure_initialized(str(cfg), trust, "bob")

    def test_the_supervisors_own_user_is_prepared_directly(
        self, tmp_path: Path, trust: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ._fake_sudo import install

        fake = install(monkeypatch)
        cfg = tmp_path / "mine"
        _write_claude_json(cfg, {})
        assert ensure_initialized(str(cfg), trust, "alice") is True
        assert ensure_initialized(str(cfg), trust, None) is False
        assert fake.calls == []
