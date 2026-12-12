"""The one sudo command-line builder: a secret is never on a command line."""

from __future__ import annotations

import subprocess

import pytest

from claude_task_runner.as_user import run_as_user
from claude_task_runner.config.linux_user import (
    SECRET_ENV_NAME,
    SudoUnavailable,
    sudo_argv,
    sudo_command,
)

TOKEN = "sk-ant-oat01-NEVER-IN-ARGV"


@pytest.fixture(autouse=True)
def sudo_on_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    real = __import__("shutil").which
    monkeypatch.setattr(
        "shutil.which", lambda name, *a, **k: "/usr/bin/sudo" if name == "sudo" else real(name)
    )


class TestNoSecretInTheCommandLine:
    def test_a_secret_goes_on_standard_input_not_in_any_argument(self) -> None:
        got = sudo_command(
            "bob",
            ["claude", "--print"],
            home="/home/bob",
            env={"CLAUDE_CONFIG_DIR": "/home/bob/.claude"},
            secrets={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN},
        )
        assert not any(TOKEN in element for element in got.argv)
        assert got.stdin == f"{TOKEN}\n"
        assert got.argv[:7] == [
            "/usr/bin/sudo", "-n", "-u", "bob", "env", "HOME=/home/bob",
            "CLAUDE_CONFIG_DIR=/home/bob/.claude",
        ]  # fmt: skip
        assert got.argv[7:9] == ["sh", "-c"]
        assert got.argv[-3:] == ["sh", "claude", "--print"]  # $0, then "$@"

    def test_without_secrets_there_is_nothing_on_standard_input(self) -> None:
        got = sudo_command("bob", ["true"], home="/home/bob")
        assert got.stdin is None
        assert got.argv == ["/usr/bin/sudo", "-n", "-u", "bob", "env", "HOME=/home/bob", "true"]

    def test_several_secrets_are_read_in_order(self) -> None:
        got = sudo_command("bob", ["x"], secrets={"A_TOKEN": "1", "B_TOKEN": "2"})
        assert got.stdin == "1\n2\n"
        script = got.argv[got.argv.index("-c") + 1]
        assert script.index("read -r A_TOKEN") < script.index("read -r B_TOKEN")

    @pytest.mark.parametrize(
        "name",
        [
            "CLAUDE_CODE_OAUTH_TOKEN",
            "ANTHROPIC_API_KEY",
            "GITLAB_PAT_TOKEN",
            "DB_PASSWORD",
            "client_secret",
            "AWS_SECRET_ACCESS_KEY",
            "SSH_PRIVATE_KEY",
        ],
    )
    def test_a_secret_looking_name_is_refused_in_env(self, name: str) -> None:
        assert SECRET_ENV_NAME.search(name)
        with pytest.raises(ValueError, match=r"looks like a secret"):
            sudo_command("bob", ["x"], env={name: "v"})
        with pytest.raises(ValueError, match=r"looks like a secret"):
            sudo_argv("bob", ["x"], env={name: "v"})

    @pytest.mark.parametrize("name", ["HOME", "CLAUDE_CONFIG_DIR", "PATH", "LANG"])
    def test_ordinary_names_are_not_taken_for_secrets(self, name: str) -> None:
        assert not SECRET_ENV_NAME.search(name)
        assert sudo_argv("bob", ["x"], env={name: "v"})[-2:] == [f"{name}=v", "x"]

    @pytest.mark.parametrize("bad", ["a b", "1A", "A=B", "A;B", ""])
    def test_a_name_that_is_not_a_variable_is_refused(self, bad: str) -> None:
        with pytest.raises(ValueError, match="not an environment variable name"):
            sudo_command("bob", ["x"], secrets={bad: "v"})

    @pytest.mark.parametrize("value", ["a\nb", "a\0b"])
    def test_a_value_that_cannot_be_one_line_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError, match="line break or a NUL"):
            sudo_command("bob", ["x"], secrets={"A_TOKEN": value})

    def test_no_sudo_is_an_error_not_a_bare_sudo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda *a, **k: None)
        with pytest.raises(SudoUnavailable):
            sudo_command("bob", ["x"], secrets={"A_TOKEN": "v"})


class TestTheHandOffWorks:
    """The wrapper's own script, run in place of ``sudo -n -u <user>``: the command sees the
    secret in its environment, and nothing else about it is visible."""

    @staticmethod
    def _run_here(argv: list[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv[4:], input=stdin, capture_output=True, text=True, check=False, cwd="/"
        )

    def test_the_command_reads_the_secret_from_its_environment_with_an_empty_stdin(self) -> None:
        command = sudo_command(
            "bob",
            ["sh", "-c", 'printf "[%s]" "$CLAUDE_CODE_OAUTH_TOKEN"; cat'],
            env={"CLAUDE_CONFIG_DIR": "/x"},
            secrets={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN},
        )
        done = self._run_here(command.argv, command.stdin)
        assert done.returncode == 0, done.stderr
        assert done.stdout == f"[{TOKEN}]"  # cat read an empty standard input

    def test_two_secrets_arrive_under_their_names(self) -> None:
        command = sudo_command(
            "bob",
            ["sh", "-c", 'printf "%s|%s" "$A_TOKEN" "$B_TOKEN"'],
            secrets={"A_TOKEN": "one two", "B_TOKEN": "t=3"},
        )
        done = self._run_here(command.argv, command.stdin)
        assert done.stdout == "one two|t=3"

    def test_a_missing_secret_stops_the_command_instead_of_running_it_without(self) -> None:
        command = sudo_command("bob", ["echo", "ran"], secrets={"A_TOKEN": "v"})
        done = self._run_here(command.argv, "")
        assert done.returncode != 0
        assert "ran" not in done.stdout

    def test_run_as_user_hands_secrets_the_same_way(self) -> None:
        seen: list[tuple[list[str], str | None]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append((cmd, kwargs.get("input")))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(cmd, 0, "", "")

        run_as_user("bob", ["true"], secrets={"A_TOKEN": TOKEN}, run=run)
        ((cmd, stdin),) = seen
        assert not any(TOKEN in element for element in cmd)
        assert stdin == f"{TOKEN}\n"

    def test_run_as_user_does_not_take_input_and_secrets_together(self) -> None:
        with pytest.raises(ValueError, match="standard input"):
            run_as_user("bob", ["true"], secrets={"A_TOKEN": "v"}, input="x")
