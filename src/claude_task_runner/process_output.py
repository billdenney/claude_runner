"""What a finished command said."""

from __future__ import annotations


def said(stdout: str | None, stderr: str | None) -> str:
    """Everything a command printed, stderr first: each stream stripped, blank ones left out.

    ``stderr or stdout`` reads stdout only when stderr is empty, so a blank line or a
    warning on stderr hides the message on stdout; a caller that looks for a phrase
    (``sign in``) or shows the reason must see both.
    """
    parts = ((stderr or "").strip(), (stdout or "").strip())
    return "\n".join(part for part in parts if part)
