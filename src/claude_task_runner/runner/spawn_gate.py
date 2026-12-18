"""Keep a stopping supervisor from abandoning a worker it is starting.

A dispatch thread starts a ``claude`` worker with ``subprocess.Popen`` and
then records the worker's pid and log path in the task's state YAML. With
``[supervisor].adopt_workers`` on (ADR-0025) dispatch threads are daemon
threads, and a stopping supervisor exits without joining them. An exit
between those two steps leaves a running worker with no pid on record:
the next supervisor can neither adopt it nor see it, demotes the task and
dispatches it again, and two workers run the same task.

A :class:`SpawnGate` covers that window. :func:`runner.dispatcher.dispatch`
calls :meth:`SpawnGate.enter` just before it writes the attempt's ``running``
state and starts the worker, and :meth:`SpawnGate.leave` once the pid is
recorded (:func:`runner.lease_dispatch.dispatch_by_lease` likewise, around its
running write and offer). :func:`supervisor.daemon.start_daemon` makes one gate
per run and calls :meth:`SpawnGate.close` before it releases the supervisor
lock. That waits, for at most a bound, for every thread inside the window, and
a daemon thread that reaches the gate afterwards starts nothing.

The gate is also where a stop is seen. Its ``stopping`` predicate reads the
supervisor's stop flag, set by the SIGTERM / SIGINT handler: from then on
:meth:`SpawnGate.enter` refuses (:class:`StopRequested`), so a dispatch thread
already past selection writes nothing and starts nothing, and
:meth:`SpawnGate.stopping` tells the dispatch loops to start no thread. A
thread inside the window when the stop arrives finishes recording its pid,
and the stop waits for it.

A forced dispatch is a request on file, consumed when its thread is spawned,
so a stop before the thread starts its attempt must not lose it.
``runner.force_dispatch.tick_consume`` takes a *claim* on the gate
(:meth:`SpawnGate.claim`) before it consumes the request, with the means to
file it again. The thread's :meth:`SpawnGate.enter` takes the claim over: from
there the request is the attempt's. Any other end of the thread drops it
(:meth:`SpawnGate.release_claim`), after filing the request again when the
stop refused it. :meth:`SpawnGate.close` waits for claims too, and
:meth:`SpawnGate.refile_claims` files again, from the stopping thread, every
request whose thread did not settle it in time.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable


class StopRequested(Exception):
    """The supervisor is stopping: the dispatch starts no worker and writes nothing."""


def _never() -> bool:
    return False


class SpawnGate:
    """Counts the dispatch threads that are starting a worker, per task.

    ``stopping`` says whether the supervisor has been asked to stop. It is read
    without a lock, so a signal handler may set what it reads.
    """

    def __init__(self, stopping: Callable[[], bool] = _never) -> None:
        self._cond = threading.Condition()
        self._starting: dict[str, int] = {}
        self._closed = False
        self._stopping = stopping
        self._claims: dict[str, Callable[[], None]] = {}
        # Claims of threads parked at the closed gate: no thread will settle them,
        # so close does not wait for them, and refile_claims files them again.
        self._abandoned: dict[str, Callable[[], None]] = {}

    def stopping(self) -> bool:
        """Whether no new worker may start: the stop was asked for, or the gate closed."""
        return self._closed or self._stopping()

    def enter(self, task_id: str) -> None:
        """Record that this thread is starting ``task_id``'s worker.

        Once the stop is asked for (``stopping``) it raises
        :class:`StopRequested` instead, and the caller writes and starts
        nothing. After :meth:`close`, a daemon thread waits here until the
        process exits, so it does not even report the refusal: the supervisor
        lock may already be another supervisor's; a forced request's claim it
        holds is handed to :meth:`refile_claims` first. A non-daemon thread
        (``adopt_workers`` off) is refused: the interpreter joins it at exit,
        and would wait forever for one parked here.
        """
        with self._cond:
            if self._closed and threading.current_thread().daemon:
                # Parked for good: a forced request's claim goes to
                # refile_claims, so the stop does not wait for it.
                refile = self._claims.pop(task_id, None)
                if refile is not None:
                    self._abandoned[task_id] = refile
                    self._cond.notify_all()
                while True:
                    self._cond.wait()
            if self.stopping():
                raise StopRequested(f"the supervisor is stopping; task {task_id} not started")
            # A forced request's claim ends here: the attempt now holds the gate.
            self._claims.pop(task_id, None)
            self._starting[task_id] = self._starting.get(task_id, 0) + 1

    def claim(self, task_id: str, refile: Callable[[], None]) -> None:
        """Hold the gate for ``task_id``'s forced request from before it is consumed
        until its thread enters the gate or drops the claim. ``refile`` files the
        request again; :meth:`refile_claims` calls it for a claim still held when the
        stop ends. Raises :class:`StopRequested` once the stop is asked for: the
        request is then left on file."""
        with self._cond:
            if self.stopping():
                raise StopRequested(
                    f"the supervisor is stopping; task {task_id}'s request is left on file"
                )
            self._claims[task_id] = refile

    def release_claim(self, task_id: str) -> None:
        """Drop ``task_id``'s claim, if it still has one: its thread has settled the
        request (filed it again, or ended its dispatch some other way)."""
        with self._cond:
            if self._claims.pop(task_id, None) is not None:
                self._cond.notify_all()

    def refile_claims(self) -> list[str]:
        """File again every request whose claim is still held, from the calling
        thread, and return their task ids, sorted. For the stopping supervisor, after
        :meth:`close`: a daemon thread may not live to file its own."""
        with self._cond:
            claims = sorted({**self._claims, **self._abandoned}.items())
            self._claims.clear()
            self._abandoned.clear()
        for _task_id, refile in claims:
            refile()
        return [task_id for task_id, _ in claims]

    def leave(self, task_id: str) -> None:
        """Record that ``task_id``'s worker has its pid on record, or that
        starting it failed.

        Raises :class:`ValueError` for a task that no thread entered with.
        """
        with self._cond:
            count = self._starting.get(task_id, 0)
            if count == 0:
                raise ValueError(f"no dispatch thread is starting a worker for task {task_id!r}")
            if count == 1:
                del self._starting[task_id]
            else:
                self._starting[task_id] = count - 1
            self._cond.notify_all()

    def close(self, timeout_s: float) -> list[str]:
        """Admit no more daemon threads, and wait up to ``timeout_s`` for
        the threads already inside and the claims still held.

        Returns the ids of the tasks whose workers were still being
        started when the wait ended, sorted: empty when every worker
        started so far has its pid on record. A claim still held is left for
        :meth:`refile_claims`. Raises :class:`ValueError`
        for a ``timeout_s`` that is negative, NaN or infinite.
        """
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError(
                f"timeout_s must be a finite number of seconds >= 0, got {timeout_s!r}"
            )
        with self._cond:
            self._closed = True
            self._cond.wait_for(lambda: not self._starting and not self._claims, timeout=timeout_s)
            return sorted(self._starting)
