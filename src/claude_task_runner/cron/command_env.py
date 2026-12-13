"""The environment for a command whose output this package reads for its wording."""

from __future__ import annotations

import os


def c_locale_env() -> dict[str, str]:
    """This process's environment with ``LC_ALL=C``, for a command whose messages are matched.

    ``crontab`` and ``systemctl`` say ``no crontab for <user>`` or ``Unit <name> not loaded`` in
    the user's language when the locale names one; ``LC_ALL=C`` gives the English the matches
    were written for, and, with gettext, makes it ignore ``LANGUAGE``. A command whose output
    is only shown to the operator keeps the locale.
    """
    return {**os.environ, "LC_ALL": "C"}
