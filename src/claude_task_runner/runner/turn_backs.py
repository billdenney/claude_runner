"""Dispatches the pre-dispatch hook turns back, as the supervisor sees them.

A dispatch thread takes its slot when it starts, and the hook runs inside
it; a hook that turns the task back (exit 1, 66 or 79) ends the thread
within seconds. Without a word from the thread, the slot stays empty until
the next tick reaps it, a whole ``[usage].poll_interval_s`` later. On a
queue whose first candidates the hook turns back, that costs a tick per
pair of slots (ADR-0042).

The supervisor keeps one :class:`TurnBackLog` for its lifetime. The tick
notes each dispatch it starts (:meth:`TurnBackLog.note_dispatch`); a
dispatch thread the hook turned back says so
(:meth:`TurnBackLog.note_turned_back`), which asks for a refill pass, and
the sleep between ticks runs one (:meth:`TurnBackLog.take_refill` hands it
the task ids whose threads to wait for). The log also keeps the last
:data:`RECENT_DISPATCH_WINDOW` dispatches with whether each was turned back,
which the supervisor writes to ``supervisor.json`` for ``runner-status``.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Iterable
from datetime import datetime

from claude_task_runner.supervisor.states import RecentDispatch

RECENT_DISPATCH_WINDOW = 50
"""How many recent dispatches ``supervisor.json`` keeps for ``runner-status``'s
turned-back count. A display window: it changes no dispatch decision."""


class TurnBackLog:
    """Thread-safe record of recent dispatches and pending refill requests.

    :meth:`note_dispatch`, :meth:`take_refill` and :meth:`recent` are called
    from the supervisor's main thread, :meth:`note_turned_back` from dispatch
    threads; one lock covers all of them.
    """

    def __init__(
        self,
        recent: Iterable[RecentDispatch] = (),
        *,
        window: int = RECENT_DISPATCH_WINDOW,
    ) -> None:
        self._lock = threading.Lock()
        self._recent: deque[RecentDispatch] = deque(recent, maxlen=window)
        self._refill: list[str] = []

    def note_dispatch(self, task_id: str, at: datetime) -> None:
        """Record a dispatch thread about to start for ``task_id``."""
        with self._lock:
            self._recent.append(RecentDispatch(task_id=task_id, at=at))

    def note_turned_back(self, task_id: str) -> None:
        """Record that the hook turned ``task_id``'s latest dispatch back, and
        ask for a refill pass. A task with no recorded dispatch (one started
        before the window, or outside the supervisor's tick) still asks."""
        with self._lock:
            for i in range(len(self._recent) - 1, -1, -1):
                entry = self._recent[i]
                if entry.task_id == task_id:
                    if not entry.turned_back:
                        self._recent[i] = entry.model_copy(update={"turned_back": True})
                    break
            self._refill.append(task_id)

    def refill_requested(self) -> bool:
        """Whether a dispatch was turned back since the last :meth:`take_refill`."""
        with self._lock:
            return bool(self._refill)

    def take_refill(self) -> list[str]:
        """The task ids turned back since the last call, oldest first; clears
        the request."""
        with self._lock:
            ids, self._refill = self._refill, []
        return ids

    def recent(self) -> list[RecentDispatch]:
        """The recorded dispatches, oldest first."""
        with self._lock:
            return list(self._recent)
