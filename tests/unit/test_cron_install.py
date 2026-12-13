"""Tests for cron.install — managed-block crontab planner."""

from __future__ import annotations

import os
import pwd
from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_task_runner.clock import FakeClock
from claude_task_runner.cron.install import (
    BEGIN_MARKER,
    END_MARKER,
    CrontabError,
    backup_crontab,
    build_block,
    build_install_plan,
    build_uninstall_plan,
    crontab_l,
    remove_block,
    replace_block,
    require_plain_cron_path,
)

WATCHDOG = Path("/usr/local/lib/claude/watchdog.sh")


def _current_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


class TestCronPathCheck:
    """The line holds the watchdog path unquoted; the rest of it is a shell command."""

    @pytest.mark.parametrize(
        "path", ["/usr/local/lib/w.sh", "/home/u-1/.cache/a_b+c@d=e:f,g/watchdog.sh"]
    )
    def test_a_plain_path_is_written_as_it_is(self, path: str) -> None:
        assert require_plain_cron_path(Path(path)) == path
        assert f"* * * * * {path}\n" in build_block(Path(path))

    @pytest.mark.parametrize(
        "bad",
        [
            " ",
            "\t",
            "\n",
            "%",
            "$",
            "'",
            '"',
            "\\",
            ";",
            "&",
            "|",
            "<",
            ">",
            "(",
            ")",
            "*",
            "?",
            "`",
            "~",
            "#",
            "!",
            "{",
            "[",
            "\u00e9",
        ],
    )
    def test_a_path_the_line_cannot_carry_is_refused_naming_the_character(self, bad: str) -> None:
        with pytest.raises(CrontabError) as excinfo:
            build_block(Path(f"/opt/a{bad}b/watchdog.sh"))
        assert repr(bad) in str(excinfo.value)
        assert "cannot carry unquoted" in str(excinfo.value)

    def test_the_install_plan_refuses_before_reading_the_crontab(self, tmp_path: Path) -> None:
        """A percent sign in a crontab line is a newline: the command would be cut in two."""
        marker = tmp_path / "crontab-was-run"
        fake = tmp_path / "crontab"
        fake.write_text(f'#!/usr/bin/env bash\ntouch "{marker}"\nexit 0\n')
        fake.chmod(0o755)
        with pytest.raises(CrontabError, match="'%'"):
            build_install_plan(watchdog_path=Path("/opt/100%/w.sh"), crontab_executable=str(fake))
        assert not marker.exists()


class TestBuildBlock:
    def test_default_schedule(self) -> None:
        out = build_block(WATCHDOG)
        assert BEGIN_MARKER in out
        assert END_MARKER in out
        assert "* * * * * /usr/local/lib/claude/watchdog.sh" in out

    def test_custom_schedule(self) -> None:
        out = build_block(WATCHDOG, schedule="*/5 * * * *")
        assert "*/5 * * * * /usr/local/lib/claude/watchdog.sh" in out


class TestReplaceBlock:
    def test_appends_when_no_existing_block(self) -> None:
        existing = "0 3 * * * /usr/local/bin/backup\n"
        new_block = build_block(WATCHDOG)
        out, existed = replace_block(existing, new_block)
        assert existed is False
        assert "0 3 * * * /usr/local/bin/backup" in out
        assert BEGIN_MARKER in out
        assert out.endswith("\n")

    def test_replaces_existing_block_in_place(self) -> None:
        existing_block = build_block(Path("/old/path/watchdog.sh"))
        existing = f"0 3 * * * /usr/local/bin/backup\n{existing_block}MAILTO=ops\n"
        new_block = build_block(WATCHDOG)
        out, existed = replace_block(existing, new_block)
        assert existed is True
        assert "/old/path/watchdog.sh" not in out
        assert "/usr/local/lib/claude/watchdog.sh" in out
        # Lines outside the block survive.
        assert "0 3 * * * /usr/local/bin/backup" in out
        assert "MAILTO=ops" in out

    def test_empty_existing(self) -> None:
        out, existed = replace_block("", build_block(WATCHDOG))
        assert existed is False
        assert out.startswith(BEGIN_MARKER)
        assert out.endswith("\n")


class TestRemoveBlock:
    def test_removes_block_only(self) -> None:
        existing = f"0 3 * * * /usr/local/bin/backup\n{build_block(WATCHDOG)}MAILTO=ops\n"
        out, existed = remove_block(existing)
        assert existed is True
        assert BEGIN_MARKER not in out
        assert END_MARKER not in out
        assert "0 3 * * * /usr/local/bin/backup" in out
        assert "MAILTO=ops" in out

    def test_no_op_when_no_block(self) -> None:
        existing = "0 3 * * * /usr/local/bin/backup\n"
        out, existed = remove_block(existing)
        assert existed is False
        assert out == existing


class TestCrontabSubprocess:
    """Exercise the ``crontab(1)`` shell-out via a fake binary."""

    def _make_fake_crontab(self, tmp_path: Path, mode: str) -> Path:
        """Create an executable shim and return its path.

        ``mode``:
        * ``"empty"`` — exits 1 with "no crontab" stderr (as Linux ``crontab -l`` does).
        * ``"populated"`` — prints a sample crontab on -l; for ``-`` reads stdin
          (success).
        * ``"broken"`` — exits 5 with arbitrary stderr.
        * ``"denied"`` — exits 1 with a refusal on stderr, as ``cron.deny`` does.
        * ``"silent_failure"`` — exits 1 with nothing on stderr.
        * ``"locale"`` — like ``"empty"``, and records ``$LC_ALL`` in ``locale.txt``.
        * ``"german"`` — says ``no crontab`` in German (``keine crontab für user``) unless run with
          ``LC_ALL=C``, as the real one does under a German locale; with a German locale set by the
          test, only an English-environment read can tell this is an empty crontab.
        * ``"busybox_empty"`` — exits 1 with busybox's wording for the invoking user's missing
          file (``crontab: can't open '<user>': No such file or directory``).
        * ``"busybox_other_user"`` — the same wording for another user's name.
        * ``"busybox_permission"`` — busybox's wording with another reason.
        * ``"busybox_exit_2"`` — busybox's wording but exit status 2.
        """
        if mode == "empty":
            body = '#!/usr/bin/env bash\nif [ "$1" = "-l" ]; then echo "no crontab for user" 1>&2; exit 1; fi\nexit 0\n'
        elif mode == "populated":
            body = (
                "#!/usr/bin/env bash\n"
                'if [ "$1" = "-l" ]; then\n'
                '  printf "0 3 * * * /usr/local/bin/backup\\nMAILTO=ops\\n"; exit 0;\n'
                "fi\n"
                'if [ "$1" = "-" ]; then\n'
                "  cat > /dev/null; exit 0;\n"
                "fi\n"
                "exit 0\n"
            )
        elif mode == "broken":
            body = '#!/usr/bin/env bash\necho "kaboom" 1>&2\nexit 5\n'
        elif mode == "denied":
            body = '#!/usr/bin/env bash\necho "You (user) are not allowed to use this program (crontab)" 1>&2\nexit 1\n'
        elif mode == "silent_failure":
            body = "#!/usr/bin/env bash\nexit 1\n"
        elif mode.startswith("busybox_"):
            who = "someone-else" if mode == "busybox_other_user" else _current_user()
            reason = (
                "Permission denied" if mode == "busybox_permission" else "No such file or directory"
            )
            status = 2 if mode == "busybox_exit_2" else 1
            body = (
                "#!/usr/bin/env bash\n"
                f"echo \"crontab: can't open '{who}': {reason}\" 1>&2\nexit {status}\n"
            )
        elif mode == "german":
            body = (
                "#!/usr/bin/env bash\n"
                'if [ "$1" = "-l" ]; then\n'
                '  if [ "${LC_ALL:-}" = C ]; then echo "no crontab for user" 1>&2;\n'
                '  else echo "keine crontab für user" 1>&2; fi\n'
                "  exit 1\nfi\nexit 0\n"
            )
        elif mode == "locale":
            body = (
                "#!/usr/bin/env bash\n"
                f'printf "%s" "$LC_ALL" > "{tmp_path}/locale.txt"\n'
                'echo "no crontab for user" 1>&2\nexit 1\n'
            )
        else:
            raise ValueError(mode)
        path = tmp_path / "crontab"
        path.write_text(body)
        path.chmod(0o755)
        return path

    def test_crontab_l_empty(self, tmp_path: Path) -> None:
        binary = self._make_fake_crontab(tmp_path, "empty")
        assert crontab_l(crontab_executable=str(binary)) == ""

    def test_crontab_l_busybox_missing_crontab_is_empty(self, tmp_path: Path) -> None:
        """busybox says ``can't open '<user>'`` where cron says ``no crontab for <user>``.
        The wording is read from busybox 1.36.1's source (miscutils/crontab.c with
        libbb/bb_cat.c and libbb/xfuncs_printf.c), not recorded from a run."""
        binary = self._make_fake_crontab(tmp_path, "busybox_empty")
        assert crontab_l(crontab_executable=str(binary)) == ""

    @pytest.mark.parametrize("mode", ["busybox_other_user", "busybox_permission", "busybox_exit_2"])
    def test_crontab_l_other_busybox_failures_are_errors(self, tmp_path: Path, mode: str) -> None:
        binary = self._make_fake_crontab(tmp_path, mode)
        with pytest.raises(CrontabError, match=r"crontab -l failed with code [12]"):
            crontab_l(crontab_executable=str(binary))

    @pytest.mark.parametrize("mode", ["denied", "silent_failure", "broken"])
    def test_crontab_l_failure_is_an_error_not_an_empty_crontab(
        self, tmp_path: Path, mode: str
    ) -> None:
        binary = self._make_fake_crontab(tmp_path, mode)
        with pytest.raises(CrontabError, match=r"crontab -l failed with code [15]"):
            crontab_l(crontab_executable=str(binary))

    @pytest.mark.parametrize("mode", ["denied", "silent_failure"])
    def test_a_failed_read_plans_no_install_and_no_uninstall(
        self, tmp_path: Path, mode: str
    ) -> None:
        """A crontab planned from a failed read would replace the user's jobs with one block."""
        binary = self._make_fake_crontab(tmp_path, mode)
        with pytest.raises(CrontabError):
            build_install_plan(watchdog_path=WATCHDOG, crontab_executable=str(binary))
        with pytest.raises(CrontabError):
            build_uninstall_plan(crontab_executable=str(binary))

    def test_crontab_l_runs_in_the_c_locale(self, tmp_path: Path) -> None:
        binary = self._make_fake_crontab(tmp_path, "locale")
        assert crontab_l(crontab_executable=str(binary)) == ""
        assert (tmp_path / "locale.txt").read_text() == "C"

    def test_a_missing_crontab_reads_as_empty_under_a_german_locale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        binary = self._make_fake_crontab(tmp_path, "german")
        assert crontab_l(crontab_executable=str(binary)) == ""

    def test_a_german_refusal_is_still_an_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the English wording of a missing crontab is recognised, and only under LC_ALL=C:
        the same stub with anything else on exit 1 stays a failure."""
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        script = tmp_path / "crontab"
        script.write_text(
            '#!/usr/bin/env bash\necho "Sie duerfen crontab nicht benutzen" 1>&2\nexit 1\n'
        )
        script.chmod(0o755)
        with pytest.raises(CrontabError, match=r"crontab -l failed with code 1: Sie duerfen"):
            crontab_l(crontab_executable=str(script))

    def test_crontab_l_populated(self, tmp_path: Path) -> None:
        binary = self._make_fake_crontab(tmp_path, "populated")
        out = crontab_l(crontab_executable=str(binary))
        assert "0 3 * * * /usr/local/bin/backup" in out
        assert "MAILTO=ops" in out

    def test_build_install_plan_diff(self, tmp_path: Path) -> None:
        binary = self._make_fake_crontab(tmp_path, "populated")
        plan = build_install_plan(
            watchdog_path=WATCHDOG,
            crontab_executable=str(binary),
        )
        assert plan.block_existed is False
        diff = "\n".join(plan.diff_lines)
        assert "+" in diff
        assert BEGIN_MARKER in diff

    def test_build_uninstall_plan_no_block(self, tmp_path: Path) -> None:
        binary = self._make_fake_crontab(tmp_path, "populated")
        plan = build_uninstall_plan(crontab_executable=str(binary))
        assert plan.block_existed is False
        assert plan.new_text == plan.existing_text


class TestBackupCrontab:
    def test_writes_timestamped_file(self, tmp_path: Path) -> None:
        clock = FakeClock(datetime(2026, 5, 4, 12, 30, 45, tzinfo=UTC))
        path = backup_crontab(
            "0 3 * * * /usr/local/bin/backup\n",
            clock=clock,
            dest_dir=tmp_path,
        )
        assert path.parent == tmp_path
        assert "20260504T123045Z" in path.name
        assert path.read_text() == "0 3 * * * /usr/local/bin/backup\n"
