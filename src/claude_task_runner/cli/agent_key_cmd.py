"""``claude-task-runner agent-key`` -- agent keys (ADR-0048 section 4).

* ``agent-key new NAME`` -- make a new random key for the agent ``NAME``. It prints the
  key once, or writes it to a new file only its owner can read (``--key-file``), and
  prints the ``[[agents]]`` entry with the key's SHA-256 for the queue's settings. The
  supervisor keeps only that digest; the key goes on the agent's host, readable by the
  agent's user only.

Exit codes: 0 on success; 1 when the key file cannot be written (it exists already, or
its directory is not there); 2 when ``NAME`` is not a valid agent name.
"""

from __future__ import annotations

from pathlib import Path

import typer

from claude_task_runner.agent.keys import key_digest, new_key, write_key_file
from claude_task_runner.config.schema import ACCOUNT_NAME_RE

app = typer.Typer(no_args_is_help=True, rich_markup_mode=None)


@app.command("new")
def new(
    name: str = typer.Argument(..., help="The agent's name, as its [[agents]] entry gives it."),
    key_file: Path | None = typer.Option(
        None,
        "--key-file",
        help=(
            "Write the key to this new file, mode 0600, instead of printing it. "
            "An existing file is never replaced."
        ),
    ),
) -> None:
    """Make a key for an agent and print its [[agents]] entry."""
    if not ACCOUNT_NAME_RE.match(name):
        typer.echo(
            f"agent name {name!r} must match {ACCOUNT_NAME_RE.pattern!r} "
            "(alnum / underscore / hyphen / dot, max 64 chars, must not start with hyphen or dot)",
            err=True,
        )
        raise typer.Exit(2)
    key = new_key()
    if key_file is not None:
        try:
            write_key_file(key_file, key)
        except OSError as exc:
            typer.echo(f"cannot write the key file {key_file}: {exc.strerror}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"Wrote the key for agent {name!r} to {key_file} (mode 0600).")
    else:
        typer.echo(f"The key for agent {name!r}; it is shown this once:")
        typer.echo("")
        typer.echo(f"    {key}")
        typer.echo("")
        typer.echo("Put it in the agent's key file, readable by the agent's user only (chmod 600).")
    typer.echo("")
    typer.echo("Add this entry to the queue's settings, with the accounts the agent serves:")
    typer.echo("")
    typer.echo("[[agents]]")
    typer.echo(f'name = "{name}"')
    typer.echo(f'key_sha256 = ["{key_digest(key)}"]')
    typer.echo('accounts = ["<account>"]')
