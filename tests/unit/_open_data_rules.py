"""Settings data that lets a task's prompt reach every provider (ADR-0047 section 4).

Without a data rule a task may go to ``anthropic`` only, so a test that routes to
another backend's account names one that allows its provider.
"""

from __future__ import annotations

from typing import Any

EVERY_PROVIDER = ["anthropic", "google", "nobody"]
"""``claude``'s, ``agy``'s and the test plugin's (``_fake_backend``) providers."""


def open_data_rules(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` (the settings as loaded) with a default data rule that allows
    :data:`EVERY_PROVIDER`."""
    data["data_rules"] = {"open": {"providers": list(EVERY_PROVIDER)}}
    data["queue"] = {**data.get("queue", {}), "default_data_rule": "open"}
    return data
