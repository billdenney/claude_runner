"""Agent keys (ADR-0048 section 4): a 256-bit key, only its SHA-256 on the
supervisor, compared in constant time, and a key file only its owner can read."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from claude_task_runner.agent.keys import (
    KEY_PREFIX,
    AgentKeyError,
    is_key,
    key_digest,
    key_matches,
    new_key,
    read_key_file,
    write_key_file,
)


def test_a_new_key_has_256_random_bits_and_its_shape() -> None:
    first, second = new_key(), new_key()
    assert first != second
    assert first.startswith(KEY_PREFIX)
    assert len(first.removeprefix(KEY_PREFIX)) == 64
    assert is_key(first)


def test_the_digest_is_the_sha256_of_the_key_text() -> None:
    key = new_key()
    assert key_digest(key) == hashlib.sha256(key.encode()).hexdigest()


def test_a_key_matches_either_of_two_digests_and_nothing_else() -> None:
    key, other = new_key(), new_key()
    assert key_matches(key, [key_digest(key)])
    assert key_matches(key, [key_digest(other), key_digest(key)])
    assert not key_matches(key, [key_digest(other)])
    assert not key_matches(key, [])


@pytest.mark.parametrize(
    "text", ["", KEY_PREFIX, KEY_PREFIX + "0" * 63, KEY_PREFIX + "G" * 64, "0" * 64]
)
def test_a_string_that_is_not_a_key_matches_nothing(text: str) -> None:
    """A digest pasted where the key belongs is not a key, even against itself."""
    assert not is_key(text)
    assert not key_matches(text, [key_digest(text) if text.isascii() else ""])


def test_a_key_file_round_trips_with_mode_0600(tmp_path: Path) -> None:
    key = new_key()
    path = tmp_path / "agent.key"
    write_key_file(path, key)
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert read_key_file(path) == key


def test_an_existing_key_file_is_not_replaced(tmp_path: Path) -> None:
    path = tmp_path / "agent.key"
    path.write_text("keep")
    with pytest.raises(FileExistsError):
        write_key_file(path, new_key())
    assert path.read_text() == "keep"


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
def test_a_key_file_others_can_read_is_refused_without_showing_the_key(
    tmp_path: Path, mode: int
) -> None:
    key = new_key()
    path = tmp_path / "agent.key"
    write_key_file(path, key)
    path.chmod(mode)
    with pytest.raises(AgentKeyError, match=f"has mode {mode:04o}") as exc:
        read_key_file(path)
    assert key not in str(exc.value)


def test_a_missing_key_file_names_the_file(tmp_path: Path) -> None:
    with pytest.raises(AgentKeyError, match=r"agent\.key"):
        read_key_file(tmp_path / "agent.key")


def test_a_symlinked_key_file_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.key"
    write_key_file(real, new_key())
    link = tmp_path / "agent.key"
    link.symlink_to(real)
    with pytest.raises(AgentKeyError):
        read_key_file(link)


def test_a_key_file_that_holds_no_key_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "agent.key"
    path.write_text("a" * 64)
    path.chmod(0o600)
    with pytest.raises(AgentKeyError, match="does not hold an agent key"):
        read_key_file(path)


def test_a_directory_is_not_a_key_file(tmp_path: Path) -> None:
    path = tmp_path / "agent.key"
    path.mkdir(mode=0o700)
    with pytest.raises(AgentKeyError, match="not a regular file"):
        read_key_file(path)


def test_a_key_file_too_large_is_refused_unread(tmp_path: Path) -> None:
    path = tmp_path / "agent.key"
    path.write_text(new_key() + "\n" + " " * 5000)
    path.chmod(0o600)
    with pytest.raises(AgentKeyError, match="too large"):
        read_key_file(path)


def test_a_key_file_of_another_user_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "agent.key"
    write_key_file(path, new_key())
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)
    with pytest.raises(AgentKeyError, match="owned by uid"):
        read_key_file(path)
