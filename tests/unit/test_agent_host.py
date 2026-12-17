"""The agent's host side: worker units, the push, the journal and its settings
(ADR-0048 sections 2, 6 and 7). Every command goes to a fake runner; nothing runs
systemd, sudo or git."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from claude_task_runner import as_user as as_user_mod
from claude_task_runner.agent.config import AgentConfigError, load_agent_config
from claude_task_runner.agent.journal import Journal, JournalEntry
from claude_task_runner.agent.units import (
    EXIT_FILE,
    TerminateFailed,
    UnitError,
    WorkerUnits,
    unit_name,
)


@pytest.fixture(autouse=True)
def _homes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The workers' users do not exist here; their homes are made up."""
    monkeypatch.setattr(as_user_mod, "user_home", lambda user: Path(f"/home/{user}"))


class Recorder:
    """A fake ``subprocess.run``: records each command (without the sudo prefix) and
    answers from ``answers``, keyed by the first words of the command."""

    def __init__(self, answers: dict[str, tuple[int, str]] | None = None) -> None:
        self.answers = answers or {}
        self.commands: list[list[str]] = []
        self.on: dict[str, Any] = {}

    def __call__(self, argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        command = list(argv)
        if "-u" in command:
            command = command[command.index("-u") + 2 :]
            if command and command[0] == "env":
                command = command[1:]
                while command and "=" in command[0]:
                    command = command[1:]
        if command[:2] == ["sh", "-c"]:
            command = command[4:]
        self.commands.append(command)
        key = " ".join(w for w in command if not w.startswith("/") and not w.startswith("-C"))
        for prefix, hook in self.on.items():
            if key.startswith(prefix):
                hook(command)
        for prefix, (code, out) in self.answers.items():
            if key.startswith(prefix):
                return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")


# -- units -----------------------------------------------------------------------------


def test_unit_names_follow_the_lease_and_are_safe() -> None:
    assert unit_name("t1", 2, 1) == "ctr-worker-t1-a2-r1"
    assert unit_name("a b/c", 1, 0) == "ctr-worker-a_20b_2fc-a1-r0"


def test_a_worker_starts_as_a_transient_service_of_the_worker_user(tmp_path: Path) -> None:
    run = Recorder()
    WorkerUnits("agy-worker", run=run).start(
        "ctr-worker-t1-a1-r0",
        argv=["agy", "-p", "go"],
        env={"TASK_ID": "t1"},
        cwd="/srv/w/t1",
        run_dir=tmp_path,
    )
    command = run.commands[0]
    assert command[:2] == ["systemd-run", "--user"]
    assert "--scope" not in command, "a service, so stopping the agent does not stop it"
    assert "--unit=ctr-worker-t1-a1-r0" in command
    assert "--working-directory=/srv/w/t1" in command
    assert "--setenv=TASK_ID=t1" in command
    assert f"--setenv=CTR_EXIT_FILE={tmp_path / EXIT_FILE}" in command
    assert command[-3:] == ["agy", "-p", "go"]


@pytest.mark.parametrize("name", ["HOME", "CLAUDE_CODE_OAUTH_TOKEN", "LD_PRELOAD", "SECRET"])
def test_a_grant_environment_beyond_the_shown_names_is_refused(tmp_path: Path, name: str) -> None:
    run = Recorder()
    with pytest.raises(UnitError, match=name):
        WorkerUnits("agy-worker", run=run).start(
            "u", argv=["agy"], env={name: "x"}, cwd="/w", run_dir=tmp_path
        )
    assert run.commands == []


@pytest.mark.parametrize(
    ("answer", "active"),
    [("active", True), ("activating", True), ("inactive", False), ("failed", False)],
)
def test_is_active_reads_systemctl(answer: str, active: bool) -> None:
    run = Recorder({"systemctl --user is-active": (0 if active else 3, answer + "\n")})
    assert WorkerUnits("w", run=run).is_active("u") is active


def test_a_unit_still_active_after_stop_is_a_terminate_failure() -> None:
    run = Recorder({"systemctl --user is-active": (0, "active")})
    with pytest.raises(TerminateFailed):
        WorkerUnits("w", run=run).stop("u")
    assert run.commands[0] == ["systemctl", "--user", "stop", "u.service"]


def test_a_systemctl_that_fails_is_an_error_not_an_answer() -> None:
    run = Recorder({"systemctl --user stop": (1, "")})
    with pytest.raises(UnitError, match="exited 1"):
        WorkerUnits("w", run=run).stop("u")


def test_a_new_deadline_timer_replaces_the_previous_one() -> None:
    run = Recorder()
    WorkerUnits("w", run=run).set_deadline(
        "u", 839.6, timer="u-deadline-2", previous="u-deadline-1"
    )
    start, stop = run.commands
    assert start[:2] == ["systemd-run", "--user"]
    assert "--unit=u-deadline-2" in start
    assert "--on-active=839s" in start
    assert start[-4:] == ["systemctl", "--user", "stop", "u.service"]
    assert stop == ["systemctl", "--user", "stop", "u-deadline-1.timer"]


def test_the_exit_code_is_read_from_the_run_directory(tmp_path: Path) -> None:
    assert WorkerUnits.exit_code(tmp_path) is None
    (tmp_path / EXIT_FILE).write_text("137\n")
    assert WorkerUnits.exit_code(tmp_path) == 137
    (tmp_path / EXIT_FILE).write_text("junk")
    assert WorkerUnits.exit_code(tmp_path) is None


# -- journal ---------------------------------------------------------------------------


def _entry(**kw: Any) -> JournalEntry:
    base: dict[str, Any] = {
        "task_id": "t1",
        "token": "tok",
        "attempt": 1,
        "restarts": 0,
        "account": "agy1.3p",
        "cwd": "/w/t1",
        "session_id": None,
        "unit": "u",
        "run_dir": "/r/u",
    }
    base.update(kw)
    return JournalEntry(**base)


def test_the_journal_round_trips_and_removes(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    journal.ensure()
    entry = _entry(acked_at=5.0, acked_boot="b")
    journal.write(entry)
    assert journal.entries() == [entry]
    journal.remove("t1")
    assert journal.entries() == []


def test_an_unreadable_journal_file_is_logged_and_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    journal = Journal(tmp_path)
    journal.ensure()
    journal.path("bad").write_text("{")
    assert journal.entries() == []
    assert "cannot be read" in caplog.text


def test_a_deadline_does_not_survive_a_reboot() -> None:
    entry = _entry(acked_at=100.0, acked_boot="b1")
    assert entry.deadline_left(900, 60, now=140.0, boot="b1") == pytest.approx(800)
    assert entry.deadline_left(900, 60, now=140.0, boot="b2") == 0
    assert entry.deadline_left(900, 60, now=1000.0, boot="b1") == 0
    assert _entry().deadline_left(900, 60, now=0.0, boot="b1") == 0


# -- settings --------------------------------------------------------------------------

GOOD = """
name = "picasso"
supervisor = "127.0.0.1:8443"
pins = ["AB:{}"]
key_file = "/etc/a/agent.key"
journal_dir = "/var/lib/a"
worker_user = "agy-worker"
workspace_root = "/srv/w"
runs_dir = "/srv/w/.ctr-runs"
accounts = ["agy1"]
slots = 2

[push]
remotes = ["{}"]
""".format(":".join(["CD"] * 31), "git@github.com:org/repo.git")


def test_the_agent_settings_load(tmp_path: Path) -> None:
    path = tmp_path / "agent.toml"
    path.write_text(GOOD)
    config = load_agent_config(path)
    assert (config.host, config.port, config.slots) == ("127.0.0.1", 8443, 2)
    assert config.pins == ["ab" + "cd" * 31]
    assert config.push.branches == ["claude/*"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (('supervisor = "127.0.0.1:8443"', 'supervisor = "nohost"'), "host:port"),
        (('journal_dir = "/var/lib/a"', 'journal_dir = "rel"'), "absolute"),
        (('worker_user = "agy-worker"', 'worker_user = "a b"'), "Linux user"),
        (("slots = 2", "slots = 0"), "greater than or equal"),
        (("slots = 2", "slots = 2\nextra = 1"), "Extra inputs"),
    ],
)
def test_bad_agent_settings_are_refused(
    tmp_path: Path, change: tuple[str, str], message: str
) -> None:
    path = tmp_path / "agent.toml"
    path.write_text(GOOD.replace(*change))
    with pytest.raises(AgentConfigError, match=message):
        load_agent_config(path)


def test_a_missing_or_broken_settings_file_is_named(tmp_path: Path) -> None:
    with pytest.raises(AgentConfigError, match="cannot read"):
        load_agent_config(tmp_path / "nope.toml")
    (tmp_path / "bad.toml").write_text("x = [")
    with pytest.raises(AgentConfigError, match="invalid TOML"):
        load_agent_config(tmp_path / "bad.toml")
