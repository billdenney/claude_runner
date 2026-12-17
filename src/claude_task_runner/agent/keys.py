"""Agent keys (ADR-0048 section 4).

Each agent has its own random 256-bit key, sent as ``Authorization: Bearer`` on
every request. The supervisor stores only each key's SHA-256 (a random key of that
size needs no slow hash), so nothing it holds is a credential. On the agent's host
the key is a file readable by the agent's user only, which :func:`read_key_file`
checks.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import stat
from collections.abc import Iterable
from pathlib import Path

KEY_BYTES = 32
"""256 bits."""

MAX_KEY_FILE_BYTES = 4096
"""A key file is read only up to this: a key and a newline need far less."""

KEY_PREFIX = "ctra1_"
"""Marks a string as an agent key of this format, so a digest pasted where the key
belongs (or the reverse) is refused by its shape."""


class AgentKeyError(ValueError):
    """A key file that cannot be used: missing, readable by others, or not a key."""


def new_key() -> str:
    """A fresh agent key: :data:`KEY_PREFIX` and 64 hex digits."""
    return KEY_PREFIX + secrets.token_hex(KEY_BYTES)


def key_digest(key: str) -> str:
    """The SHA-256 (lowercase hex) of ``key``, as ``[[agents]].key_sha256`` holds it."""
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def is_key(text: str) -> bool:
    """Whether ``text`` has the shape of a key from :func:`new_key`."""
    body = text.removeprefix(KEY_PREFIX)
    return (
        text.startswith(KEY_PREFIX)
        and len(body) == 2 * KEY_BYTES
        and all(c in "0123456789abcdef" for c in body)
    )


def key_matches(key: str, digests: Iterable[str]) -> bool:
    """Whether ``key``'s digest is one of ``digests``, compared in constant time.

    Every digest is compared, so the time taken does not say which one matched.
    """
    if not is_key(key):
        return False
    mine = key_digest(key).encode("ascii")
    found = False
    for digest in digests:
        found |= hmac.compare_digest(mine, digest.encode("ascii"))
    return found


def read_key_file(path: Path) -> str:
    """The key in ``path``, which must be a regular file no group or other user can read.

    Raises :class:`AgentKeyError` naming the file (never its content) when it is
    missing, is not a regular file, is not this user's, can be read by another user, is
    larger than
    :data:`MAX_KEY_FILE_BYTES`, or holds no key.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise AgentKeyError(f"agent key file {path}: {exc.strerror}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AgentKeyError(f"agent key file {path} is not a regular file")
        if st.st_uid != os.getuid():
            raise AgentKeyError(
                f"agent key file {path} is owned by uid {st.st_uid}, not by this user "
                f"(uid {os.getuid()})"
            )
        if st.st_mode & 0o077:
            raise AgentKeyError(
                f"agent key file {path} has mode {stat.S_IMODE(st.st_mode):04o}: "
                "it must be readable by its owner only (chmod 600)"
            )
        if st.st_size > MAX_KEY_FILE_BYTES:
            raise AgentKeyError(
                f"agent key file {path} is {st.st_size} bytes: too large to hold an agent key"
            )
        with os.fdopen(fd, encoding="ascii", errors="replace", closefd=False) as fh:
            text = fh.read(MAX_KEY_FILE_BYTES + 1).strip()
    finally:
        os.close(fd)
    if not is_key(text):
        raise AgentKeyError(f"agent key file {path} does not hold an agent key")
    return text


def write_key_file(path: Path, key: str) -> None:
    """Write ``key`` to a new file ``path``, mode 0600. An existing file is not replaced."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(key + "\n")
