"""Tests for cron.systemd_unit — --user systemd unit installer."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from claude_task_runner.config.loader import CONFIG_ERROR_EXIT_STATUS, load_settings
from claude_task_runner.config.schema import (
    MAX_DURATION_S,
    REAPER_THRESHOLD_FLOORS,
    TaskCapsSettings,
    WatchdogSettings,
)
from claude_task_runner.cron import systemd_unit
from claude_task_runner.cron.systemd_unit import (
    _SYSTEMD_MAX_UNSIGNED,
    _SYSTEMD_MAX_WHOLE_SECONDS,
    RELOADED_DIRECTIVES,
    START_DIRECTIVES,
    UNIT_NAME,
    SystemdError,
    UnitSettingError,
    apply_plan,
    build_install_plan,
    build_unit_text,
    changed_directives,
    changed_start_directives,
    is_systemd_user_available,
    is_unit_active,
    require_plain_unit_path,
    uninstall,
    unit_exec_start,
    unit_queue,
)

_START = (
    "/usr/local/bin/claude-task-runner supervisor start --queue /q --config /q/claude_runner.toml"
)

_DEFAULTS = load_settings(None).watchdog
"""The package's ``[watchdog]`` defaults: 30 s, 600 s and 5."""

_CAPS = load_settings(None).task_caps
"""The package's ``[task_caps]`` defaults: ``max_duration_s_per_task`` is 14400 s."""

_UNIT_BEFORE_WATCHDOG = """\
[Unit]
Description=Claude Code task-runner supervisor
After=default.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
Environment=TERM=xterm-256color
Environment=PATH=%h/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/local/bin/claude-task-runner supervisor start --queue /q --config /q/claude_runner.toml
ExecStop=-/usr/local/bin/claude-task-runner supervisor stop --queue /q --config /q/claude_runner.toml
WorkingDirectory=/q
KillMode=process
TimeoutStopSec=30
Restart=on-failure
RestartSec=30
RestartPreventExitStatus=0
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
"""
"""The unit ``build_unit_text`` wrote for ``_START`` before it read
``[watchdog]``, when RestartSec, StartLimitBurst and
StartLimitIntervalSec were hardcoded. Captured from that code."""


def _with_config_error_status(unit: str) -> str:
    """``unit`` with the one line that changed when a configuration error
    (exit 78) stopped restarting the unit; every other line is as captured."""
    assert unit.count("RestartPreventExitStatus=0\n") == 1
    return unit.replace("RestartPreventExitStatus=0\n", "RestartPreventExitStatus=0 78\n")


_DRAIN_UNIT_BEFORE_TASK_CAPS = """\
[Unit]
Description=Claude Code task-runner supervisor
After=default.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
Type=simple
Environment=TERM=xterm-256color
Environment=PATH=%h/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/local/bin/claude-task-runner supervisor start --queue /q --config /q/claude_runner.toml
ExecStop=-/usr/local/bin/claude-task-runner supervisor drain --queue /q --config /q/claude_runner.toml --no-wait
WorkingDirectory=/q
KillMode=process
TimeoutStopSec=14400
Restart=on-failure
RestartSec=30
RestartPreventExitStatus=0
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
"""
"""The unit ``build_unit_text`` wrote for ``_START`` with adoption off
before it read ``[task_caps]``, when ``TimeoutStopSec`` was 14400 whatever
the cap. Captured from that code."""


def _only_line(text: str, key: str) -> str:
    """Return the unit's single ``<key>=`` line."""
    lines = [ln for ln in text.splitlines() if ln.startswith(f"{key}=")]
    assert len(lines) == 1, f"expected exactly one {key}= line, got {lines!r}"
    return lines[0]


def _watchdog(**overrides: float) -> WatchdogSettings:
    """The package defaults with ``overrides``, validated like a TOML."""
    return WatchdogSettings.model_validate({**_DEFAULTS.model_dump(), **overrides})


def _unvalidated_watchdog(**overrides: float) -> WatchdogSettings:
    """The package defaults with ``overrides`` the schema is not asked about.

    For a span the schema refuses, such as ``inf`` or one past its ten-year
    ceiling: only a model built without validation can bring one to the unit."""
    return WatchdogSettings.model_construct(**{**_DEFAULTS.model_dump(), **overrides})


class TestBuildUnitText:
    def test_includes_required_sections(self) -> None:
        text = build_unit_text(
            supervisor_command="/usr/bin/claude-task-runner supervisor start",
            queue_dir=Path("/queue"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
        )
        assert "[Unit]" in text
        assert "[Service]" in text
        assert "[Install]" in text
        assert "ExecStart=/usr/bin/claude-task-runner supervisor start" in text
        assert "WorkingDirectory=/queue" in text
        assert "Restart=on-failure" in text
        assert "WantedBy=default.target" in text

    def test_clean_exit_does_not_restart(self) -> None:
        text = build_unit_text(
            supervisor_command="/usr/bin/claude-task-runner supervisor start",
            queue_dir=Path("/queue"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
        )
        # Exit status 0 is a clean stop or finished drain; no relaunch loop.
        assert "RestartPreventExitStatus=0" in text

    def test_includes_drain_execstop_when_adoption_off(self) -> None:
        """With adoption OFF, ExecStop runs ``supervisor drain --no-wait``
        so systemctl stop/restart goes through the graceful-drain path
        (the historical PR-11 wiring, plus the ``-`` prefix)."""
        text = build_unit_text(
            supervisor_command=_START,
            queue_dir=Path("/q"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            adopt_workers=False,
        )
        # Same binary path as ExecStart so the operator's pipx install is
        # honoured, the same --queue / --config so drain targets the right
        # state file, and the `-` prefix so systemd ignores its exit status.
        assert _only_line(text, "ExecStop") == (
            "ExecStop=-/usr/local/bin/claude-task-runner supervisor drain "
            "--queue /q --config /q/claude_runner.toml --no-wait"
        )

    def test_includes_fast_stop_execstop_when_adoption_on(self) -> None:
        """ADR-0025: with adoption ON (the default), ExecStop runs
        ``supervisor stop`` (a SIGTERM) so the daemon's fast stop trips —
        the supervisor exits promptly and file-backed workers survive."""
        text = build_unit_text(
            supervisor_command=_START, queue_dir=Path("/q"), watchdog=_DEFAULTS, task_caps=_CAPS
        )
        assert _only_line(text, "ExecStop") == (
            "ExecStop=-/usr/local/bin/claude-task-runner supervisor stop "
            "--queue /q --config /q/claude_runner.toml"
        )
        # Fast stop does NOT drain.
        assert "supervisor drain" not in text
        assert "--no-wait" not in text

    def test_only_execstop_ignores_its_exit_status(self) -> None:
        """ExecStop carries systemd's ``-`` prefix in both modes: after a
        clean exit the supervisor has removed its PID file, so ExecStop
        exits 1, and without the prefix the unit would end
        ``failed (Result: exit-code)``. ExecStart stays unprefixed so a
        supervisor that fails still counts as failed for
        ``Restart=on-failure``."""
        for adopt in (True, False):
            text = build_unit_text(
                supervisor_command=_START,
                queue_dir=Path("/q"),
                watchdog=_DEFAULTS,
                task_caps=_CAPS,
                adopt_workers=adopt,
            )
            assert _only_line(text, "ExecStart") == f"ExecStart={_START}"
            assert _only_line(text, "ExecStop").startswith(
                "ExecStop=-/usr/local/bin/claude-task-runner supervisor "
            )

    def test_kill_mode_process(self) -> None:
        """KillMode=process so dispatched claude subprocesses survive
        systemd's SIGKILL escalation on the main PID — in BOTH modes."""
        for adopt in (True, False):
            text = build_unit_text(
                supervisor_command="x",
                queue_dir=Path("/q"),
                watchdog=_DEFAULTS,
                task_caps=_CAPS,
                adopt_workers=adopt,
            )
            assert "KillMode=process" in text

    def test_timeout_stop_sec_default_short_when_adoption_on(self) -> None:
        """ADR-0025: with adoption ON (default) the supervisor fast-stops,
        so TimeoutStopSec drops to a short 30s bound instead of the 4h
        drain ceiling — a `systemctl restart` is near-instant."""
        text = build_unit_text(
            supervisor_command="x", queue_dir=Path("/q"), watchdog=_DEFAULTS, task_caps=_CAPS
        )
        assert _only_line(text, "TimeoutStopSec") == "TimeoutStopSec=30"

    def test_timeout_stop_sec_default_matches_max_task_duration_when_adoption_off(self) -> None:
        """With adoption OFF, TimeoutStopSec is [task_caps].max_duration_s_per_task,
        14400 s (4h) by default, so the drain has time to finish the
        longest task the cap allows."""
        text = build_unit_text(
            supervisor_command="x",
            queue_dir=Path("/q"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            adopt_workers=False,
        )
        assert _only_line(text, "TimeoutStopSec") == "TimeoutStopSec=14400"

    def test_clean_stop_exit_does_not_restart(self) -> None:
        """RestartPreventExitStatus=0 — a clean stop/drain-exit means the
        operator asked for stop/restart, NOT a crash. systemd's stop
        sequence handles the eventual fresh-start when needed
        (``systemctl restart`` runs stop then start; ``stop`` alone
        leaves it stopped). Restart=on-failure only fires for crashes."""
        text = build_unit_text(
            supervisor_command="x", queue_dir=Path("/q"), watchdog=_DEFAULTS, task_caps=_CAPS
        )
        assert "Restart=on-failure" in text
        assert "RestartPreventExitStatus=0" in text

    def test_a_configuration_error_does_not_restart(self) -> None:
        """``supervisor start`` exits 78 (EX_CONFIG) when its queue TOML or an
        account's runner-account.toml does not load. A restart would fail the
        same way, so the unit stops instead and the journal says why."""
        text = build_unit_text(
            supervisor_command="x", queue_dir=Path("/q"), watchdog=_DEFAULTS, task_caps=_CAPS
        )
        assert CONFIG_ERROR_EXIT_STATUS == os.EX_CONFIG == 78
        assert _only_line(text, "RestartPreventExitStatus") == "RestartPreventExitStatus=0 78"


_UNIT_LINE_OF = {
    "restart_cooldown_s": "RestartSec",
    "crash_loop_threshold": "StartLimitBurst",
    "restart_backoff_max_s": "StartLimitIntervalSec",
}
"""The unit line each ``[watchdog]`` key sets."""

_CRON_ONLY = {
    "transient_config_escalation_s": (
        "systemd retries a start that exits 1 up to StartLimitBurst, then fails the unit"
    ),
}
"""``[watchdog]`` keys only the cron watchdog reads, and what systemd does instead."""


def _unit(watchdog: WatchdogSettings) -> str:
    return build_unit_text(
        supervisor_command=_START, queue_dir=Path("/q"), watchdog=watchdog, task_caps=_CAPS
    )


_CONTROL_CHARS = ["\n", "\r", "\t", "\x00", "\x0b", "\x1b", "\x1f", "\x7f"]
_ARGUMENT_CHARS = [" ", "%", "$", '"', "'", "\\", *_CONTROL_CHARS]
_ARGUMENT_FORBIDDEN = "whitespace, a control character or any of % $ \" ' \\"
_VALUE_FORBIDDEN = "% or a control character"


def _refusal(what: str, text: str, char: str, *, argument: bool) -> str:
    """The exact message for ``char`` in ``text``: the character, the line and what to use."""
    line = "an ExecStart= argument" if argument else "a unit value"
    forbidden = _ARGUMENT_FORBIDDEN if argument else _VALUE_FORBIDDEN
    return (
        f"{what} {text!r} holds {char!r}, which the unit file cannot carry unquoted in {line}; "
        f"use a path without {forbidden}"
    )


class TestPlainUnitPaths:
    """The unit writes paths without quoting or escaping them; what is refused depends on the line."""

    @pytest.mark.parametrize("argument", [True, False])
    @pytest.mark.parametrize(
        "path", ["/q", "/home/u/queues/a-b_c.d", "/home/u/@x/+y/~z", "/q/\u00e9", "/q;x", "/q&x|y"]
    )
    def test_a_plain_path_is_returned_unchanged(self, path: str, argument: bool) -> None:
        """``;`` is a separator only as a word of its own, so inside a path it is literal."""
        assert require_plain_unit_path(Path(path), "the queue directory", argument=argument) == path

    @pytest.mark.parametrize("char", _ARGUMENT_CHARS)
    def test_an_argument_with_a_character_systemd_reads_is_refused_naming_it(
        self, char: str
    ) -> None:
        text = f"/q{char}x"
        with pytest.raises(UnitSettingError) as excinfo:
            require_plain_unit_path(text, "--queue", argument=True)
        assert str(excinfo.value) == _refusal("--queue", text, char, argument=True)

    @pytest.mark.parametrize("char", [" ", "$", '"', "'", "\\"])
    def test_a_value_takes_what_is_literal_in_it(self, char: str) -> None:
        """WorkingDirectory= takes the rest of the line: a space, a quote or a backslash inside
        the path is literal there."""
        assert (
            require_plain_unit_path(f"/q{char}x", "the queue directory", argument=False)
            == f"/q{char}x"
        )

    @pytest.mark.parametrize("char", ["%", *_CONTROL_CHARS])
    def test_a_value_is_refused_for_the_specifier_and_control_characters(self, char: str) -> None:
        text = f"/q{char}x"
        with pytest.raises(UnitSettingError) as excinfo:
            require_plain_unit_path(text, "the queue directory", argument=False)
        assert str(excinfo.value) == _refusal("the queue directory", text, char, argument=False)

    @pytest.mark.parametrize("argument", [True, False])
    @pytest.mark.parametrize(
        "directive", ["ExecStartPre=/bin/evil", "User=root\nExecStart=/bin/evil"]
    )
    def test_a_newline_cannot_write_a_directive_into_the_unit(
        self, argument: bool, directive: str
    ) -> None:
        """A newline ends the directive: a path holding one would add any directive it names."""
        text = f"/q\n{directive}"
        with pytest.raises(UnitSettingError) as excinfo:
            require_plain_unit_path(text, "the queue directory", argument=argument)
        assert str(excinfo.value) == _refusal("the queue directory", text, "\n", argument=argument)

    def test_the_unit_text_never_holds_a_directive_the_queue_path_named(self) -> None:
        with pytest.raises(UnitSettingError, match=r"holds '\\n'"):
            build_unit_text(
                supervisor_command="/usr/bin/claude-task-runner supervisor start",
                queue_dir=Path("/q\nExecStartPre=/bin/evil"),
                watchdog=_DEFAULTS,
                task_caps=_CAPS,
            )

    def test_a_value_ending_with_a_backslash_is_refused(self) -> None:
        """A trailing backslash joins the next line to the value."""
        with pytest.raises(UnitSettingError) as excinfo:
            require_plain_unit_path("/q/dir\\", "the queue directory", argument=False)
        assert str(excinfo.value) == (
            "the queue directory '/q/dir\\\\' ends with a backslash, which a unit file reads as "
            "a line continuation; use a path that does not end with one"
        )

    @pytest.mark.parametrize("text", [" /q", "/q ", " /q "])
    def test_a_value_with_whitespace_at_either_end_is_refused(self, text: str) -> None:
        """A unit file strips a value, so the path would not be the one given."""
        with pytest.raises(UnitSettingError) as excinfo:
            require_plain_unit_path(text, "the queue directory", argument=False)
        assert str(excinfo.value) == (
            f"the queue directory {text!r} starts or ends with whitespace, which a unit file "
            "strips from a value; use a path without it"
        )

    @pytest.mark.parametrize("argument", [True, False])
    def test_the_percent_sign_is_refused_for_every_line_naming_it(self, argument: bool) -> None:
        with pytest.raises(UnitSettingError) as excinfo:
            require_plain_unit_path("/q%h", "the queue directory", argument=argument)
        assert repr("%") in str(excinfo.value)
        assert "the queue directory '/q%h'" in str(excinfo.value)

    def test_the_unit_text_refuses_a_queue_directory_with_a_percent_sign(self) -> None:
        with pytest.raises(UnitSettingError, match=r"the queue directory .* holds '%'"):
            build_unit_text(
                supervisor_command="/usr/bin/claude-task-runner supervisor start",
                queue_dir=Path("/my%queue"),
                watchdog=_DEFAULTS,
                task_caps=_CAPS,
            )

    def test_the_unit_text_takes_a_queue_directory_with_a_space_in_its_value(self) -> None:
        text = build_unit_text(
            supervisor_command="/usr/bin/claude-task-runner supervisor start",
            queue_dir=Path("/my queue"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
        )
        assert "WorkingDirectory=/my queue\n" in text

    def test_the_install_plan_refuses_it_before_reading_or_writing_anything(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(UnitSettingError, match="the queue directory"):
            build_install_plan(
                supervisor_command="/usr/bin/claude-task-runner supervisor start",
                queue_dir=Path("/q%h"),
                watchdog=_DEFAULTS,
                task_caps=_CAPS,
                unit_path=tmp_path / "ctr.service",
            )
        assert list(tmp_path.iterdir()) == []


class TestRestartPolicyFromWatchdog:
    """The unit's restart policy comes from the queue's ``[watchdog]``."""

    def test_package_defaults_reproduce_the_hardcoded_unit(self) -> None:
        """A queue that sets no ``[watchdog]`` gets the same unit as before,
        but for the configuration-error exit status."""
        assert _unit(_DEFAULTS) == _with_config_error_status(_UNIT_BEFORE_WATCHDOG)

    def test_each_key_sets_its_line(self) -> None:
        text = _unit(
            _watchdog(restart_cooldown_s=120, restart_backoff_max_s=1800, crash_loop_threshold=9)
        )
        assert _only_line(text, "RestartSec") == "RestartSec=120"
        assert _only_line(text, "StartLimitBurst") == "StartLimitBurst=9"
        assert _only_line(text, "StartLimitIntervalSec") == "StartLimitIntervalSec=1800"

    def test_every_watchdog_key_sets_exactly_its_line(self) -> None:
        """Each ``[watchdog]`` key changes its own unit line and nothing else.

        Walks the schema, so a key added to ``[watchdog]`` later fails
        here until it has a unit line in ``_UNIT_LINE_OF``, or is listed in
        ``_CRON_ONLY`` with what systemd does instead, and then changes no
        line."""
        assert set(_UNIT_LINE_OF) | set(_CRON_ONLY) == set(WatchdogSettings.model_fields)
        assert not set(_UNIT_LINE_OF) & set(_CRON_ONLY)
        before = _unit(_DEFAULTS).splitlines()
        for key, unit_key in _UNIT_LINE_OF.items():
            default = getattr(_DEFAULTS, key)
            after = _unit(_watchdog(**{key: default * 2})).splitlines()
            changed = [(old, new) for old, new in zip(before, after, strict=True) if old != new]
            assert changed == [(f"{unit_key}={default:g}", f"{unit_key}={default * 2:g}")], key
        for key in _CRON_ONLY:
            default = getattr(_DEFAULTS, key)
            assert _unit(_watchdog(**{key: default * 2})).splitlines() == before, key

    @pytest.mark.parametrize(
        ("seconds", "written"),
        [
            (30, "30"),
            (0.25, "0.25"),
            (30.5, "30.5"),
            # Rounded to systemd's resolution of one microsecond.
            (30.1234567, "30.123457"),
            # Python writes these two as 1e-05 and 1e-07, which systemd rejects.
            (1e-5, "0.00001"),
            (1e-7, "0"),
            # The schema's ceiling: ten years.
            (MAX_DURATION_S, "315360000"),
        ],
    )
    def test_seconds_are_written_as_systemd_reads_them(self, seconds: float, written: str) -> None:
        text = _unit(_watchdog(restart_cooldown_s=seconds, restart_backoff_max_s=seconds))
        assert _only_line(text, "RestartSec") == f"RestartSec={written}"
        assert _only_line(text, "StartLimitIntervalSec") == f"StartLimitIntervalSec={written}"

    def test_the_longest_span_systemd_accepts_is_written_exactly(self) -> None:
        """Past the schema's ten-year ceiling, so only a model built without
        validation brings it here; it is still written to the microsecond."""
        seconds = _SYSTEMD_MAX_WHOLE_SECONDS + 0.5
        text = _unit(
            _unvalidated_watchdog(restart_cooldown_s=seconds, restart_backoff_max_s=seconds)
        )
        assert _only_line(text, "RestartSec") == "RestartSec=18446744073708.5"
        assert _only_line(text, "StartLimitIntervalSec") == "StartLimitIntervalSec=18446744073708.5"

    @pytest.mark.parametrize("key", ["restart_cooldown_s", "restart_backoff_max_s"])
    def test_a_span_longer_than_systemd_accepts_is_refused(self, key: str) -> None:
        """systemd would ignore the line and fall back to its own default.

        The schema's ten-year ceiling keeps such a span out of a loaded
        config, so only a model built without validation can bring one."""
        with pytest.raises(UnitSettingError) as excinfo:
            _unit(_unvalidated_watchdog(**{key: float(_SYSTEMD_MAX_WHOLE_SECONDS + 1)}))
        assert str(excinfo.value) == (
            f"[watchdog].{key} = 18446744073709.0 is longer than systemd accepts (18446744073708 s)"
        )

    @pytest.mark.parametrize("key", ["restart_cooldown_s", "restart_backoff_max_s"])
    def test_an_infinite_span_is_refused(self, key: str) -> None:
        """The schema rejects ``inf`` (``tests/unit/test_settings_finite.py``),
        so only a model built without validation can bring one here."""
        with pytest.raises(UnitSettingError) as excinfo:
            _unit(_unvalidated_watchdog(**{key: float("inf")}))
        assert str(excinfo.value) == f"[watchdog].{key} = inf is not a finite number of seconds"

    def test_the_largest_burst_systemd_accepts_is_written(self) -> None:
        text = _unit(_watchdog(crash_loop_threshold=_SYSTEMD_MAX_UNSIGNED))
        assert _only_line(text, "StartLimitBurst") == "StartLimitBurst=4294967295"

    def test_a_burst_larger_than_systemd_accepts_is_refused(self) -> None:
        with pytest.raises(UnitSettingError) as excinfo:
            _unit(_watchdog(crash_loop_threshold=_SYSTEMD_MAX_UNSIGNED + 1))
        assert str(excinfo.value) == (
            "[watchdog].crash_loop_threshold = 4294967296 is more than systemd accepts (4294967295)"
        )


def _task_caps(**overrides: object) -> TaskCapsSettings:
    """The package defaults with ``overrides``, validated like a TOML."""
    return TaskCapsSettings.model_validate({**_CAPS.model_dump(), **overrides})


def _unvalidated_caps(max_duration_s_per_task: float) -> TaskCapsSettings:
    """The package defaults with a cap the schema is not asked about, such as ``inf``."""
    return TaskCapsSettings.model_construct(
        **{**_CAPS.model_dump(), "max_duration_s_per_task": max_duration_s_per_task}
    )


def _drain_unit(task_caps: TaskCapsSettings) -> str:
    return build_unit_text(
        supervisor_command=_START,
        queue_dir=Path("/q"),
        watchdog=_DEFAULTS,
        task_caps=task_caps,
        adopt_workers=False,
    )


class TestDrainStopTimeout:
    """With adoption off, a stop waits for in-flight tasks as long as
    ``[task_caps].max_duration_s_per_task`` lets them run."""

    def test_package_defaults_reproduce_the_hardcoded_unit(self) -> None:
        """A queue that sets no cap gets the same unit as before, byte for byte,
        but for the configuration-error exit status."""
        assert _drain_unit(_CAPS) == _with_config_error_status(_DRAIN_UNIT_BEFORE_TASK_CAPS)

    @pytest.mark.parametrize(
        ("cap", "written"),
        [
            (14400, "14400"),
            (28800, "28800"),
            # No cap: the stop waits for as long as the tasks run.
            (0, "infinity"),
            (3600.5, "3600.5"),
            # Rounded to systemd's resolution of one microsecond.
            (30.1234567, "30.123457"),
            # Python writes this as 1e-05, which systemd rejects.
            (1e-5, "0.00001"),
            # The schema's ceiling: ten years.
            (MAX_DURATION_S, "315360000"),
        ],
    )
    def test_the_cap_is_the_timeout(self, cap: float, written: str) -> None:
        text = _drain_unit(_task_caps(max_duration_s_per_task=cap))
        assert _only_line(text, "TimeoutStopSec") == f"TimeoutStopSec={written}"

    def test_only_the_duration_cap_reaches_the_unit(self) -> None:
        """Each ``[task_caps]`` key but the duration cap leaves the unit as it
        was, and the cap changes its TimeoutStopSec line and nothing else.

        Walks the schema, so a key added to ``[task_caps]`` later is checked
        here too."""
        before = _drain_unit(_CAPS).splitlines()
        intervals = {threshold: interval for threshold, interval, _ in REAPER_THRESHOLD_FLOORS}
        seen = []
        for key, default in _CAPS.model_dump().items():
            other = (not default) if isinstance(default, bool) else default * 2 + 1
            if key in intervals:
                # A reaper threshold must span two of its write intervals.
                other = max(other, 2 * getattr(_CAPS, intervals[key]))
            after = _drain_unit(_task_caps(**{key: other})).splitlines()
            changed = [(old, new) for old, new in zip(before, after, strict=True) if old != new]
            if key == "max_duration_s_per_task":
                assert changed == [("TimeoutStopSec=14400", "TimeoutStopSec=28801")], key
            else:
                assert changed == [], key
            seen.append(key)
        assert seen == list(TaskCapsSettings.model_fields)

    def test_a_cap_longer_than_systemd_accepts_is_refused(self) -> None:
        """systemd would ignore the line and wait its own ``DefaultTimeoutStopSec=``, 90 s.

        The schema's ten-year ceiling keeps such a cap out of a loaded
        config, so only a model built without validation can bring one."""
        with pytest.raises(UnitSettingError) as excinfo:
            _drain_unit(_unvalidated_caps(float(_SYSTEMD_MAX_WHOLE_SECONDS + 1)))
        assert str(excinfo.value) == (
            "[task_caps].max_duration_s_per_task = 18446744073709.0 is longer than systemd "
            "accepts (18446744073708 s)"
        )

    def test_an_infinite_cap_is_refused(self) -> None:
        """No limit is spelled 0; ``inf`` is not a span systemd can parse."""
        with pytest.raises(UnitSettingError) as excinfo:
            _drain_unit(_unvalidated_caps(float("inf")))
        assert str(excinfo.value) == (
            "[task_caps].max_duration_s_per_task = inf is not a finite number of seconds"
        )

    def test_a_cap_under_half_a_microsecond_is_refused(self) -> None:
        """It would be written as ``TimeoutStopSec=0``, which systemd 255 reads
        as no timeout at all (``TimeoutStopUSec=infinity``), not a short one."""
        with pytest.raises(UnitSettingError) as excinfo:
            _drain_unit(_task_caps(max_duration_s_per_task=1e-7))
        assert str(excinfo.value) == (
            "[task_caps].max_duration_s_per_task = 1e-07 rounds to 0 at systemd's resolution "
            "of one microsecond, and systemd reads TimeoutStopSec=0 as no timeout"
        )

    @pytest.mark.parametrize(
        "cap", [0, 1e-7, 28800, float(_SYSTEMD_MAX_WHOLE_SECONDS + 1), float("inf")]
    )
    def test_the_fast_stop_unit_ignores_the_cap(self, cap: float) -> None:
        """With adoption on, a stop leaves the workers running (ADR-0025), so
        the unit waits a fixed 30 s, and no cap is refused."""
        text = build_unit_text(
            supervisor_command=_START,
            queue_dir=Path("/q"),
            watchdog=_DEFAULTS,
            task_caps=_unvalidated_caps(cap),
        )
        assert text == _with_config_error_status(_UNIT_BEFORE_WATCHDOG)


_SYSTEMD_ANALYZE = shutil.which("systemd-analyze")


def _timespan_microseconds(systemd_analyze: str, span: str) -> Decimal:
    """The microseconds ``systemd-analyze timespan`` reads ``span`` as."""
    proc = subprocess.run(
        [systemd_analyze, "timespan", span],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    match = re.search(r"(?:μs|us): (\d+)", proc.stdout)
    assert match is not None, proc.stdout
    return Decimal(match.group(1))


def _verify(unit_dir: Path, text: str) -> str:
    """What ``systemd-analyze verify`` prints about ``text`` as a unit.

    Its exit status says nothing here: a line systemd cannot parse gets
    a warning, and ``verify`` still exits 0."""
    assert _SYSTEMD_ANALYZE is not None
    unit = unit_dir / "ctr-verify.service"
    unit.write_text(text, encoding="utf-8")
    proc = subprocess.run(
        [_SYSTEMD_ANALYZE, "verify", "--man=no", str(unit)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return proc.stdout + proc.stderr


@pytest.fixture
def systemd_analyze() -> str:
    if _SYSTEMD_ANALYZE is None:
        pytest.skip("systemd-analyze is not installed")
    return _SYSTEMD_ANALYZE


@pytest.fixture
def verify_dir(systemd_analyze: str, tmp_path: Path) -> Path:
    """A directory to verify units in; skips where ``verify`` has warnings of its own."""
    baseline = _verify(tmp_path, "[Unit]\nDescription=baseline\n\n[Service]\nExecStart=/bin/true\n")
    if baseline:
        pytest.skip(f"systemd-analyze verify is not usable here: {baseline.strip()}")
    return tmp_path


class TestSystemdParsesTheUnit:
    """The unit text against systemd's own parser, where one is installed."""

    def test_the_check_sees_a_line_systemd_ignores(self, verify_dir: Path) -> None:
        """Guards the checks below: they would pass on no warnings at all."""
        out = _verify(
            verify_dir,
            "[Unit]\nDescription=t\nStartLimitBurst=4294967296\n\n"
            "[Service]\nExecStart=/bin/true\nRestartSec=1e-05\n",
        )
        assert "Failed to parse unsigned value, ignoring: 4294967296" in out
        assert "Failed to parse sec value, ignoring: 1e-05" in out

    @pytest.mark.parametrize(
        "overrides",
        [
            {},
            {
                "restart_cooldown_s": 0.25,
                "restart_backoff_max_s": 30.1234567,
                "crash_loop_threshold": _SYSTEMD_MAX_UNSIGNED,
            },
            {"restart_cooldown_s": 1e-5, "restart_backoff_max_s": 1e-7, "crash_loop_threshold": 1},
            {"restart_cooldown_s": MAX_DURATION_S, "restart_backoff_max_s": MAX_DURATION_S},
        ],
        ids=["defaults", "fractional", "tiny", "longest"],
    )
    def test_systemd_parses_every_line(self, verify_dir: Path, overrides: dict[str, float]) -> None:
        queue = verify_dir / "q"
        queue.mkdir()
        text = build_unit_text(
            supervisor_command=f"/bin/true supervisor start --queue {queue}",
            queue_dir=queue,
            watchdog=_watchdog(**overrides),
            task_caps=_CAPS,
        )
        assert _verify(verify_dir, text) == ""

    @pytest.mark.parametrize(
        "cap",
        [14400, 28800, 0, 3600.5, 1e-5, MAX_DURATION_S],
        ids=["default", "longer", "no-cap", "fractional", "tiny", "longest"],
    )
    def test_systemd_parses_the_drain_unit(self, verify_dir: Path, cap: float) -> None:
        queue = verify_dir / "q"
        queue.mkdir()
        text = build_unit_text(
            supervisor_command=f"/bin/true supervisor start --queue {queue}",
            queue_dir=queue,
            watchdog=_DEFAULTS,
            task_caps=_task_caps(max_duration_s_per_task=cap),
            adopt_workers=False,
        )
        assert _verify(verify_dir, text) == ""

    @pytest.mark.parametrize("cap", [28800, 30.1234567, 1e-5, MAX_DURATION_S])
    def test_systemd_reads_the_cap_as_the_timeout(self, systemd_analyze: str, cap: float) -> None:
        """To within half a microsecond, systemd's resolution."""
        line = _only_line(_drain_unit(_task_caps(max_duration_s_per_task=cap)), "TimeoutStopSec")
        written = line.removeprefix("TimeoutStopSec=")
        microseconds = _timespan_microseconds(systemd_analyze, written)
        assert microseconds == Decimal(written) * 1_000_000
        assert abs(microseconds - Decimal(repr(cap)) * 1_000_000) <= Decimal("0.5")

    def test_systemd_reads_no_cap_as_no_timeout(self, systemd_analyze: str) -> None:
        line = _only_line(_drain_unit(_task_caps(max_duration_s_per_task=0)), "TimeoutStopSec")
        # USEC_INFINITY, which systemd prints as "infinity".
        assert _timespan_microseconds(
            systemd_analyze, line.removeprefix("TimeoutStopSec=")
        ) == Decimal(2**64 - 1)

    @pytest.mark.parametrize("seconds", [30, 0.25, 30.1234567, 1e-5, 1e-7, MAX_DURATION_S])
    def test_systemd_reads_what_watchdog_says(self, systemd_analyze: str, seconds: float) -> None:
        """To within half a microsecond, systemd's resolution."""
        line = _only_line(_unit(_watchdog(restart_cooldown_s=seconds)), "RestartSec")
        written = line.removeprefix("RestartSec=")
        microseconds = _timespan_microseconds(systemd_analyze, written)
        assert microseconds == Decimal(written) * 1_000_000
        assert abs(microseconds - Decimal(repr(seconds)) * 1_000_000) <= Decimal("0.5")

    def test_the_longest_span_is_the_one_systemd_accepts(self, systemd_analyze: str) -> None:
        def _timespan(text: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [systemd_analyze, "timespan", text],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

        assert _timespan(str(_SYSTEMD_MAX_WHOLE_SECONDS)).returncode == 0
        too_long = _timespan(str(_SYSTEMD_MAX_WHOLE_SECONDS + 1))
        assert too_long.returncode != 0
        assert "out of range" in too_long.stderr


class TestBuildInstallPlan:
    def test_default_path(self, tmp_path: Path) -> None:
        plan = build_install_plan(
            supervisor_command="/usr/bin/claude-task-runner supervisor start",
            queue_dir=Path("/queue"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            unit_path=tmp_path / f"{UNIT_NAME}.service",
        )
        assert plan.unit_path.name == f"{UNIT_NAME}.service"
        assert plan.block_existed is False
        assert plan.enable_command[0] == "systemctl"
        assert "--user" in plan.enable_command

    def test_block_existed_when_file_present(self, tmp_path: Path) -> None:
        path = tmp_path / f"{UNIT_NAME}.service"
        path.write_text("[Unit]\nDescription=Old\n")
        plan = build_install_plan(
            supervisor_command="/usr/bin/x",
            queue_dir=Path("/q"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            unit_path=path,
        )
        assert plan.block_existed is True

    def test_existing_text_is_none_without_a_unit(self, tmp_path: Path) -> None:
        plan = build_install_plan(
            supervisor_command=_START,
            queue_dir=Path("/q"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            unit_path=tmp_path / f"{UNIT_NAME}.service",
        )
        assert plan.existing_text is None

    def test_existing_text_is_the_units_text(self, tmp_path: Path) -> None:
        path = tmp_path / f"{UNIT_NAME}.service"
        path.write_text(_UNIT_BEFORE_WATCHDOG, encoding="utf-8")
        plan = build_install_plan(
            supervisor_command=_START,
            queue_dir=Path("/q"),
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            unit_path=path,
        )
        assert plan.existing_text == _UNIT_BEFORE_WATCHDOG


class TestApplyPlan:
    def _make_fake_systemctl(self, tmp_path: Path, *, fail: bool = False) -> Path:
        if fail:
            body = '#!/usr/bin/env bash\necho "permission denied" 1>&2\nexit 1\n'
        else:
            body = "#!/usr/bin/env bash\nexit 0\n"
        p = tmp_path / "systemctl"
        p.write_text(body)
        p.chmod(0o755)
        return p

    def test_writes_unit_file(self, tmp_path: Path) -> None:
        unit_path = tmp_path / "claude-task-runner.service"
        plan = build_install_plan(
            supervisor_command="/usr/bin/x",
            queue_dir=tmp_path,
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            unit_path=unit_path,
        )
        binary = self._make_fake_systemctl(tmp_path)
        apply_plan(plan, systemctl_executable=str(binary))
        assert unit_path.exists()
        assert "ExecStart=/usr/bin/x" in unit_path.read_text()

    def test_apply_propagates_systemctl_failure(self, tmp_path: Path) -> None:
        unit_path = tmp_path / "claude-task-runner.service"
        plan = build_install_plan(
            supervisor_command="/usr/bin/x",
            queue_dir=tmp_path,
            watchdog=_DEFAULTS,
            task_caps=_CAPS,
            unit_path=unit_path,
        )
        binary = self._make_fake_systemctl(tmp_path, fail=True)
        with pytest.raises(SystemdError):
            apply_plan(plan, systemctl_executable=str(binary))


class TestUninstall:
    def test_removes_existing_unit(self, tmp_path: Path) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\nDescription=Test\n")
        existed = uninstall(
            unit_path=unit_path,
            systemctl_executable="/usr/bin/true",
        )
        assert existed is True
        assert not unit_path.exists()

    def test_returns_false_when_absent(self, tmp_path: Path) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        existed = uninstall(
            unit_path=unit_path,
            systemctl_executable="/usr/bin/true",
        )
        assert existed is False

    def test_a_reload_that_exits_non_zero_is_logged_and_the_file_is_still_removed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The file is already gone, so a reload that fails is something to see, not to stop at."""
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\nDescription=Test\n")
        binary = tmp_path / "systemctl"
        binary.write_text(
            '#!/usr/bin/env bash\nif [ "$2" = daemon-reload ]; then\n'
            '  echo "Failed to reload" 1>&2\n  exit 1\nfi\n'
        )
        binary.chmod(0o755)
        with caplog.at_level("WARNING", logger="claude_task_runner.cron.systemd_unit"):
            existed = uninstall(unit_path=unit_path, systemctl_executable=str(binary))
        assert existed is True
        assert not unit_path.exists()
        assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
            f"systemctl uninstall step '{binary} --user daemon-reload' returned 1: Failed to reload"
        ]

    def test_successful_uninstall_logs_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """rc=0 from every systemctl step → no WARNING noise."""
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\nDescription=Test\n")
        good = tmp_path / "systemctl"
        good.write_text("#!/usr/bin/env bash\nexit 0\n")
        good.chmod(0o755)
        with caplog.at_level("WARNING", logger="claude_task_runner.cron.systemd_unit"):
            uninstall(unit_path=unit_path, systemctl_executable=str(good))
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []


class TestUninstallOrder:
    """What systemd is told, and what is on disk each time it is told."""

    @staticmethod
    def _recording_systemctl(tmp_path: Path, unit_path: Path) -> tuple[Path, Path]:
        log = tmp_path / "calls.log"
        script = tmp_path / "systemctl"
        script.write_text(
            "#!/usr/bin/env bash\n"
            f'if [ -e "{unit_path}" ]; then seen=present; else seen=absent; fi\n'
            f'echo "$* unit=$seen" >> "{log}"\n'
        )
        script.chmod(0o755)
        return script, log

    def test_the_reload_comes_after_the_unit_file_is_gone(self, tmp_path: Path) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\nDescription=Test\n")
        script, log = self._recording_systemctl(tmp_path, unit_path)
        assert uninstall(unit_path=unit_path, systemctl_executable=str(script)) is True
        assert log.read_text().splitlines() == [
            f"--user disable --now {UNIT_NAME}.service unit=present",
            "--user daemon-reload unit=absent",
        ]

    def test_with_no_unit_file_both_steps_still_run(self, tmp_path: Path) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        script, log = self._recording_systemctl(tmp_path, unit_path)
        assert uninstall(unit_path=unit_path, systemctl_executable=str(script)) is False
        assert log.read_text().splitlines() == [
            f"--user disable --now {UNIT_NAME}.service unit=absent",
            "--user daemon-reload unit=absent",
        ]

    def test_a_file_that_cannot_be_removed_still_gets_the_reload_and_the_error(
        self, tmp_path: Path
    ) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.mkdir()  # exists, and unlink() refuses a directory
        script, log = self._recording_systemctl(tmp_path, unit_path)
        with pytest.raises(OSError):
            uninstall(unit_path=unit_path, systemctl_executable=str(script))
        assert log.read_text().splitlines()[-1] == "--user daemon-reload unit=present"

    @staticmethod
    def _failing_disable(tmp_path: Path, message: str, code: int = 1) -> tuple[Path, Path]:
        """A systemctl whose ``disable`` exits ``code`` with ``message`` on stderr."""
        log = tmp_path / "calls.log"
        script = tmp_path / "systemctl"
        script.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$*" >> "{log}"\n'
            'if [ "$2" = disable ]; then\n'
            f"  echo {shlex.quote(message)} >&2\n"
            f"  exit {code}\n"
            "fi\n"
        )
        script.chmod(0o755)
        return script, log

    @pytest.mark.parametrize(
        "message",
        [
            f"Failed to disable unit: Unit file {UNIT_NAME}.service does not exist.",
            f"Failed to disable unit: Unit {UNIT_NAME}.service does not exist",
            f"Failed to stop {UNIT_NAME}.service: Unit {UNIT_NAME}.service not loaded.",
        ],
        ids=["file missing", "unit missing", "not loaded"],
    )
    def test_a_unit_systemd_does_not_know_is_not_a_failure(
        self, tmp_path: Path, message: str
    ) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\n")
        script, log = self._failing_disable(tmp_path, message)
        assert uninstall(unit_path=unit_path, systemctl_executable=str(script)) is True
        assert not unit_path.exists()
        assert log.read_text().splitlines()[-1] == "--user daemon-reload"

    @pytest.mark.parametrize(
        "message",
        [
            "Failed to connect to user scope bus via local transport: No such file or directory",
            "Failed to disable unit: Access denied",
            "Failed to disable unit: Unit other.service does not exist",
            "",
        ],
        ids=["no bus", "access denied", "another unit", "no message"],
    )
    def test_any_other_failure_to_disable_is_an_error_that_leaves_everything_in_place(
        self, tmp_path: Path, message: str
    ) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\n")
        script, log = self._failing_disable(tmp_path, message, code=3)
        with pytest.raises(SystemdError) as excinfo:
            uninstall(unit_path=unit_path, systemctl_executable=str(script))
        assert f"--user disable --now {UNIT_NAME}.service failed with exit 3: {message}" in str(
            excinfo.value
        )
        assert unit_path.exists()
        assert log.read_text().splitlines() == [f"--user disable --now {UNIT_NAME}.service"]

    def test_a_reload_that_raises_does_not_replace_the_error_of_removing_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.mkdir()  # exists, and unlink() refuses a directory
        script, _log = self._recording_systemctl(tmp_path, unit_path)
        real = systemd_unit._run_uninstall_step

        def reload_explodes(argv: list[str]) -> None:
            if argv[-1] == "daemon-reload":
                raise OSError("the reload went wrong")
            real(argv)

        monkeypatch.setattr(systemd_unit, "_run_uninstall_step", reload_explodes)
        with pytest.raises(OSError) as excinfo:
            uninstall(unit_path=unit_path, systemctl_executable=str(script))
        assert isinstance(excinfo.value, IsADirectoryError | PermissionError)
        assert excinfo.value.__notes__ == [
            f"{script} --user daemon-reload also failed: OSError('the reload went wrong')"
        ]

    def test_without_systemctl_the_file_is_still_removed(self, tmp_path: Path) -> None:
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\n")
        assert (
            uninstall(unit_path=unit_path, systemctl_executable="no-such-systemctl-12345") is True
        )
        assert not unit_path.exists()


class TestWhatSystemctlSaysInAnotherLanguage:
    """The wording of systemctl follows the locale; what is matched is read in English.

    Each stub answers in German unless it is run with ``LC_ALL=C``, as the real one does when
    the user's locale is German."""

    @staticmethod
    def _german_unless_c(tmp_path: Path, body: str) -> Path:
        script = tmp_path / "systemctl"
        script.write_text("#!/usr/bin/env bash\n" + body)
        script.chmod(0o755)
        return script

    def test_an_unknown_unit_reads_as_not_installed_whatever_the_users_locale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        script = self._german_unless_c(
            tmp_path,
            'if [ "$2" = disable ]; then\n'
            '  if [ "${LC_ALL:-}" = C ]; then\n'
            f'    echo "Failed to disable unit: Unit file {UNIT_NAME}.service does not exist." >&2\n'
            "  else\n"
            f'    echo "Deaktivieren der Unit fehlgeschlagen: Unit-Datei {UNIT_NAME}.service existiert nicht." >&2\n'
            "  fi\n  exit 1\nfi\n",
        )
        unit_path = tmp_path / f"{UNIT_NAME}.service"
        unit_path.write_text("[Unit]\n")
        assert uninstall(unit_path=unit_path, systemctl_executable=str(script)) is True
        assert not unit_path.exists()

    def test_a_unit_that_is_active_reads_as_active(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        script = self._german_unless_c(
            tmp_path, 'if [ "${LC_ALL:-}" = C ]; then echo active; else echo aktiv; fi\n'
        )
        assert is_unit_active(systemctl_executable=str(script)) is True

    def test_a_running_user_manager_reads_as_running(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
        script = self._german_unless_c(
            tmp_path, 'if [ "${LC_ALL:-}" = C ]; then echo running; else echo laeuft; fi\n'
        )
        assert is_systemd_user_available(systemctl_executable=str(script)) is True


class TestIsSystemdUserAvailable:
    def test_missing_systemctl_returns_false(self) -> None:
        # An obviously-missing executable name returns False without raising.
        assert is_systemd_user_available(systemctl_executable="this-doesnt-exist-12345") is False

    def test_failing_systemctl_returns_false(self, tmp_path: Path) -> None:
        body = "#!/usr/bin/env bash\nexit 127\n"
        p = tmp_path / "systemctl"
        p.write_text(body)
        p.chmod(0o755)
        assert is_systemd_user_available(systemctl_executable=str(p)) is False


def test_unit_text_includes_term_and_path_environment() -> None:
    """Regression: systemd-user units start with a near-empty environment.
    Without TERM the pexpect-driven `claude /usage` TUI can't render; without
    `~/.local/bin` on PATH `shutil.which("claude")` returns None for pipx
    installs and the supervisor's safe_poll() raises UsageCaptureSpawnError
    forever. The generated unit must inject both.
    """
    text = build_unit_text(
        supervisor_command="/usr/bin/claude-task-runner supervisor start",
        queue_dir=Path("/home/bill/queue"),
        watchdog=_DEFAULTS,
        task_caps=_CAPS,
    )
    assert "Environment=TERM=" in text
    assert "Environment=PATH=" in text
    # PATH must include the user's local bin so pipx-installed Claude resolves.
    assert "%h/.local/bin" in text or "/.local/bin" in text


def _unit_for(
    queue: str,
    *,
    watchdog: WatchdogSettings,
    exe: str = "/usr/local/bin/claude-task-runner",
    task_caps: TaskCapsSettings = _CAPS,
    adopt_workers: bool = True,
) -> str:
    return build_unit_text(
        supervisor_command=f"{exe} supervisor start --queue {queue}",
        queue_dir=Path(queue),
        watchdog=watchdog,
        task_caps=task_caps,
        adopt_workers=adopt_workers,
    )


class TestDirectiveClassification:
    """Whether a running supervisor sees a changed line depends on the directive."""

    def test_the_sets_do_not_overlap(self) -> None:
        assert not START_DIRECTIVES & RELOADED_DIRECTIVES

    @pytest.mark.parametrize("adopt_workers", [True, False])
    def test_every_directive_the_unit_writes_is_classified(self, adopt_workers: bool) -> None:
        """A directive added to build_unit_text must be placed in one set."""
        text = _unit_for("/q", watchdog=_DEFAULTS, adopt_workers=adopt_workers)
        keys = {
            line.partition("=")[0]
            for line in text.splitlines()
            if "=" in line and not line.startswith("[")
        }
        assert keys == START_DIRECTIVES | RELOADED_DIRECTIVES


class TestChangedStartDirectives:
    def test_no_old_unit(self) -> None:
        assert changed_start_directives(None, _unit_for("/q", watchdog=_DEFAULTS)) == []

    def test_same_unit(self) -> None:
        text = _unit_for("/q", watchdog=_DEFAULTS)
        assert changed_start_directives(text, text) == []

    def test_another_queue(self) -> None:
        old = _unit_for("/a", watchdog=_DEFAULTS)
        new = _unit_for("/b", watchdog=_DEFAULTS)
        assert changed_start_directives(old, new) == ["ExecStart", "WorkingDirectory"]

    def test_another_executable(self) -> None:
        old = _unit_for("/q", exe="/old/venv/bin/claude-task-runner", watchdog=_DEFAULTS)
        new = _unit_for("/q", watchdog=_DEFAULTS)
        assert changed_start_directives(old, new) == ["ExecStart"]

    def test_restart_policy_applies_at_reload(self) -> None:
        """Verified on systemd 255: RestartSec and StartLimit* apply without a restart."""
        old = _unit_for("/q", watchdog=_DEFAULTS)
        new = _unit_for(
            "/q",
            watchdog=_watchdog(
                restart_cooldown_s=7, restart_backoff_max_s=700, crash_loop_threshold=9
            ),
        )
        assert old != new
        assert changed_start_directives(old, new) == []

    def test_stop_wiring_applies_at_the_next_stop(self) -> None:
        """Verified on systemd 255: a changed ExecStop runs at the next stop."""
        old = _unit_for("/q", watchdog=_DEFAULTS, adopt_workers=True)
        new = _unit_for("/q", watchdog=_DEFAULTS, adopt_workers=False)
        assert old != new
        assert changed_start_directives(old, new) == []

    def test_stop_timeout_applies_at_the_next_stop(self) -> None:
        """Verified on systemd 255: a reloaded TimeoutStopSec times the next stop.

        A throwaway unit started with 60 and reloaded with 3 stopped in 3 s;
        one reloaded from 3 to 8 took 8 s."""
        old = _unit_for("/q", watchdog=_DEFAULTS, adopt_workers=False)
        new = _unit_for(
            "/q",
            watchdog=_DEFAULTS,
            task_caps=_task_caps(max_duration_s_per_task=28800),
            adopt_workers=False,
        )
        assert old != new
        assert changed_start_directives(old, new) == []

    def test_a_hand_edited_environment(self) -> None:
        new = _unit_for("/q", watchdog=_DEFAULTS)
        old = new.replace("Environment=TERM=xterm-256color", "Environment=TERM=dumb")
        assert changed_start_directives(old, new) == ["Environment"]

    def test_a_directive_the_old_unit_lacked(self) -> None:
        new = _unit_for("/q", watchdog=_DEFAULTS)
        old = "\n".join(ln for ln in new.splitlines() if not ln.startswith("StandardError="))
        assert changed_start_directives(old, new) == ["StandardError"]

    def test_comments_and_sections_are_not_directives(self) -> None:
        new = _unit_for("/q", watchdog=_DEFAULTS)
        old = "# ExecStart=/elsewhere\n; WorkingDirectory=/elsewhere\n" + new
        assert changed_start_directives(old, new) == []


class TestChangedDirectives:
    def test_same_unit(self) -> None:
        text = _unit_for("/q", watchdog=_DEFAULTS)
        assert changed_directives(text, text) == []

    def test_every_changed_directive_is_named(self) -> None:
        """Unlike changed_start_directives, the ones systemd reloads count too."""
        old = _unit_for("/q", watchdog=_DEFAULTS, adopt_workers=True)
        new = _unit_for(
            "/q",
            watchdog=_watchdog(
                restart_cooldown_s=7, restart_backoff_max_s=700, crash_loop_threshold=9
            ),
            adopt_workers=False,
        )
        assert changed_directives(old, new) == [
            "ExecStop",
            "RestartSec",
            "StartLimitBurst",
            "StartLimitIntervalSec",
            "TimeoutStopSec",
        ]

    def test_a_directive_on_one_side_only(self) -> None:
        new = _unit_for("/q", watchdog=_DEFAULTS)
        old = new + "Nice=5\n"
        assert changed_directives(old, new) == ["Nice"]


class TestUnitExecStart:
    def test_the_command_install_wrote(self) -> None:
        assert unit_exec_start(_unit_for("/q", watchdog=_DEFAULTS)) == (
            "/usr/local/bin/claude-task-runner supervisor start --queue /q"
        )

    def test_none_without_one(self) -> None:
        assert unit_exec_start("[Unit]\nDescription=x\n") is None


class TestUnitQueue:
    def test_the_working_directory(self) -> None:
        assert unit_queue(_unit_for("/some/queue", watchdog=_DEFAULTS)) == Path("/some/queue")

    def test_a_unit_without_one(self) -> None:
        assert unit_queue("[Unit]\nDescription=Old\n") is None


def _fake_systemctl(tmp_path: Path, output: str, code: int) -> str:
    """A systemctl that answers ``--user is-active`` for this unit, and fails otherwise."""
    path = tmp_path / "systemctl"
    path.write_text(
        "#!/usr/bin/env bash\n"
        f'[ "$*" = "--user is-active {UNIT_NAME}.service" ] || exit 99\n'
        f"echo {output}\n"
        f"exit {code}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return str(path)


class TestIsUnitActive:
    def test_active(self, tmp_path: Path) -> None:
        assert is_unit_active(_fake_systemctl(tmp_path, "active", 0)) is True

    @pytest.mark.parametrize(
        ("output", "code"),
        [("inactive", 3), ("failed", 3), ("activating", 3), ("active", 1)],
    )
    def test_anything_else(self, tmp_path: Path, output: str, code: int) -> None:
        """A unit about to restart after a crash starts its next process afresh."""
        assert is_unit_active(_fake_systemctl(tmp_path, output, code)) is False

    def test_missing_systemctl(self) -> None:
        assert is_unit_active("this-doesnt-exist-12345") is False
