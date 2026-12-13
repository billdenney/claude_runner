"""The one sudo command-line builder: a secret is never on a command line."""

from __future__ import annotations

import subprocess

import pytest

from claude_task_runner.as_user import run_as_user
from claude_task_runner.config.linux_user import (
    ENV_PAIR_NAMES,
    SECRET_NAMES,
    SudoUnavailable,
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
        got = sudo_command(
            "bob", ["x"], secrets={"CLAUDE_CODE_OAUTH_TOKEN": "1", "CTR_PROBE_TOKEN": "2"}
        )
        assert got.stdin == "1\n2\n"
        script = got.argv[got.argv.index("-c") + 1]
        assert script.index("read -r CLAUDE_CODE_OAUTH_TOKEN") < script.index(
            "read -r CTR_PROBE_TOKEN"
        )

    @pytest.mark.parametrize("name", sorted(ENV_PAIR_NAMES))
    def test_a_listed_name_travels_as_an_argument(self, name: str) -> None:
        assert sudo_command("bob", ["x"], env={name: "v"}).argv[-2:] == [f"{name}=v", "x"]

    @pytest.mark.parametrize(
        "name",
        [
            # What the old substring rule refused for its looks, and the harmless names beside it:
            # a name does not say what a value is, so only the listed ones travel.
            "MAX_TOKENS",
            "TOKENIZERS_PARALLELISM",
            "LANG",
            "PATH",
            # What it let through under a name that does not look secret.
            "GITLAB_PAT",
            "DB_PASS",
            "AWS_ACCESS_KEY_ID",
            "SESSION",
        ],
    )
    def test_any_other_name_is_refused_as_an_argument_and_says_where_a_secret_goes(
        self, name: str
    ) -> None:
        assert name not in ENV_PAIR_NAMES
        with pytest.raises(ValueError, match=r"may not be given on the command line.*`secrets=`"):
            sudo_command("bob", ["x"], env={name: "v"})

    @pytest.mark.parametrize(
        "name", ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "client_secret", "DB_PASSWORD"]
    )
    def test_a_token_name_is_refused_as_an_argument(self, name: str) -> None:
        with pytest.raises(ValueError, match=r"may not be given on the command line"):
            sudo_command("bob", ["x"], env={name: "v"})

    @pytest.mark.parametrize("name", sorted(SECRET_NAMES))
    def test_a_listed_secret_name_is_handed_over(self, name: str) -> None:
        got = sudo_command("bob", ["x"], secrets={name: "v"})
        assert got.stdin == "v\n"
        assert f"IFS= read -r {name} && export {name}" in got.argv[got.argv.index("-c") + 1]

    @pytest.mark.parametrize(
        "name",
        [
            # Names the user's sh or the dynamic loader reads before or while it runs the command.
            "PATH",
            "IFS",
            "ENV",
            "BASH_ENV",
            "CDPATH",
            "PS1",
            "PS4",
            "PROMPT_COMMAND",
            "SHELLOPTS",
            "BASHOPTS",
            "GLOBIGNORE",
            "HOME",
            "SHELL",
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "BASH_FUNC_x%%",
            # Not a name at all.
            "a b",
            "1A",
            "A=B",
            "A;B",
            "",
        ],
    )
    def test_a_name_a_shell_reads_or_that_is_not_listed_is_never_exported(self, name: str) -> None:
        with pytest.raises(ValueError, match="may not be handed over as a secret"):
            sudo_command("bob", ["x"], secrets={name: "v"})

    @pytest.mark.parametrize("value", ["a\nb", "a\0b"])
    def test_a_value_that_cannot_be_one_line_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError, match="line break or a NUL"):
            sudo_command("bob", ["x"], secrets={"CTR_PROBE_TOKEN": value})

    def test_no_sudo_is_an_error_not_a_bare_sudo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("shutil.which", lambda *a, **k: None)
        with pytest.raises(SudoUnavailable):
            sudo_command("bob", ["x"], secrets={"CTR_PROBE_TOKEN": "v"})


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
            ["sh", "-c", 'printf "%s|%s" "$CLAUDE_CODE_OAUTH_TOKEN" "$CTR_PROBE_TOKEN"'],
            secrets={"CLAUDE_CODE_OAUTH_TOKEN": "one two", "CTR_PROBE_TOKEN": "t=3"},
        )
        done = self._run_here(command.argv, command.stdin)
        assert done.stdout == "one two|t=3"

    def test_a_missing_secret_stops_the_command_instead_of_running_it_without(self) -> None:
        command = sudo_command("bob", ["echo", "ran"], secrets={"CTR_PROBE_TOKEN": "v"})
        done = self._run_here(command.argv, "")
        assert done.returncode != 0
        assert "ran" not in done.stdout

    def test_run_as_user_hands_secrets_the_same_way(self) -> None:
        seen: list[tuple[list[str], str | None]] = []

        def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append((cmd, kwargs.get("input")))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(cmd, 0, "", "")

        run_as_user("bob", ["true"], secrets={"CTR_PROBE_TOKEN": TOKEN}, run=run)
        ((cmd, stdin),) = seen
        assert not any(TOKEN in element for element in cmd)
        assert stdin == f"{TOKEN}\n"

    def test_run_as_user_does_not_take_input_and_secrets_together(self) -> None:
        with pytest.raises(ValueError, match="standard input"):
            run_as_user("bob", ["true"], secrets={"CTR_PROBE_TOKEN": "v"}, input="x")
