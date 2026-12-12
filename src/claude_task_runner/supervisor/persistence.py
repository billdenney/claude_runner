"""Atomic JSON persistence for :class:`SupervisorSnapshot`.

Mirror of :mod:`queue.store`'s atomic-write pattern: tempfile +
``os.replace`` so a concurrent reader (the watchdog) always sees a
complete file.

Stored at ``<queue>/.claude_task_runner/supervisor.json`` per
``[supervisor].state_file``.

Migrates an older file one way at load time, one version at a time:

* v2 → v3: the legacy single-account top-level fields wrap into
  ``accounts["default"]`` and un-attributed ``in_flight_task_ids``
  become attributed ``InFlightRecord`` entries.
* v3 → v4 (ADR-0022): any persisted ``state="paused_weekly"`` or
  ``state="end_of_week_push"`` rewrites to ``"idle"`` (both top-level
  and inside every ``accounts[*]``) and ``scheduled_wakeup_at``
  clears so the next tick recomputes wakeups against the new
  trace-following curve. In-flight tasks survive verbatim.
* v4 → v5: a persisted ``state="stopped"`` rewrites to ``"idle"`` (top
  level and inside every ``accounts[*]``). Nothing ever entered
  ``stopped`` (``supervisor stop`` sends SIGTERM), so only a hand-edited
  file can carry it. Wakeups and in-flight tasks are untouched.
* v5 → v6: only the version changes. The new ``target_concurrency``
  field starts as ``None`` (no cap beyond ``max_concurrency``) until each
  account's next throttle decision sets it.
* v6 → v7: every state that takes tasks (``idle``, ``dispatching``,
  ``slowing_down``) rewrites to ``no_reading``, top level and inside
  every ``accounts[*]``, with its target and wakeup cleared. v7 requires
  a recent clean reading before an account takes tasks, and an older
  file records no reading time. Throttled and ``error_drift`` states
  take no tasks already and are kept, as are in-flight tasks.
* v7 → v8: only the version changes. The new ``policy_error`` field
  starts as ``None`` until the next tick reads each account's
  ``runner-account.toml``.
* v8 → v9: only the version changes. ``last_5h_util_pct`` may now be
  ``null``, for an account whose reading reports no 5-hour window
  (ADR-0038); every v8 value is still valid.
* v9 → v10: only the version changes. The new ``recent_dispatches`` list
  (ADR-0042) starts empty.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from claude_task_runner.queue.store import queue_runtime_dir, runtime_path
from claude_task_runner.supervisor.states import (
    SUPERVISOR_SCHEMA_VERSION,
    AccountState,
    SupervisorSnapshot,
    SupervisorState,
)


class SupervisorPersistenceError(ValueError):
    """Reading or writing ``supervisor.json`` failed."""


def supervisor_state_file(queue_dir: Path, state_file: str = "supervisor.json") -> Path:
    """Like :func:`supervisor_state_path`, without creating the runtime
    directory, for a caller that only reads the snapshot."""
    return runtime_path(queue_dir) / state_file


def supervisor_state_path(queue_dir: Path, state_file: str = "supervisor.json") -> Path:
    """Resolve ``<queue>/.claude_task_runner/<state_file>``."""
    return queue_runtime_dir(queue_dir) / state_file


_LEGACY_FIELDS_FOR_ACCOUNT_STATE = (
    "state",
    "since",
    "last_5h_util_pct",
    "last_weekly_util_pct",
    "last_5h_reset_at",
    "last_weekly_reset_at",
    "scheduled_wakeup_at",
    "consecutive_clean_polls",
    "last_drift_message",
)


def _migrate_v2_to_v3(
    payload: dict[str, Any], default_account_name: str = "default"
) -> dict[str, Any]:
    """Upgrade a v2 supervisor.json payload to v3 semantics.

    v2's top-level fields collapse into a single
    ``accounts[<default_account_name>]`` entry; legacy task ids in
    ``in_flight_task_ids`` are mapped to ``InFlightRecord`` objects
    whose ``started_at`` defaults to the snapshot's ``since`` (no
    per-task started_at was recorded in v2). One-way migration.
    """
    migrated = dict(payload)
    migrated["schema_version"] = 3

    acct_payload: dict[str, Any] = {
        key: migrated[key]
        for key in _LEGACY_FIELDS_FOR_ACCOUNT_STATE
        if key in migrated and migrated[key] is not None
    }
    if "state" not in acct_payload:
        acct_payload["state"] = SupervisorState.IDLE.value
    if "since" not in acct_payload:
        acct_payload["since"] = datetime(2026, 1, 1).isoformat()
    migrated["accounts"] = {default_account_name: acct_payload}

    legacy_in_flight = migrated.get("in_flight_task_ids") or []
    started_at = acct_payload["since"]
    migrated["in_flight"] = [
        {"task_id": tid, "account": default_account_name, "started_at": started_at}
        for tid in legacy_in_flight
    ]
    return migrated


_DROPPED_STATES_V4 = frozenset({"paused_weekly", "end_of_week_push"})
"""States removed by ADR-0022. Any persisted snapshot carrying one
is rewritten to ``idle`` so the next tick reclassifies under the new
trace-following rule."""


_DROPPED_STATES_V5 = frozenset({"stopped"})
"""Removed because nothing ever entered it: ``supervisor stop`` sends
SIGTERM, and the ``request_stop`` helper that set it had no caller."""


def _rewrite_dropped_states(
    payload: dict[str, Any], dropped: frozenset[str], *, clear_wakeups: bool
) -> dict[str, Any]:
    """Rewrite any ``state`` in ``dropped`` to ``"idle"``.

    Applies at the top level and inside every ``accounts[*]`` entry. With
    ``clear_wakeups``, also clears every ``scheduled_wakeup_at`` so the
    next tick recomputes them. In-flight task records are preserved
    verbatim: state migrations never kill running tasks.
    """
    migrated = dict(payload)
    top_state = migrated.get("state")
    if isinstance(top_state, str) and top_state in dropped:
        migrated["state"] = SupervisorState.IDLE.value
    if clear_wakeups:
        migrated["scheduled_wakeup_at"] = None

    accounts = migrated.get("accounts")
    if isinstance(accounts, dict):
        new_accounts: dict[str, Any] = {}
        for name, acct in accounts.items():
            if not isinstance(acct, dict):
                new_accounts[name] = acct
                continue
            acct_copy = dict(acct)
            acct_state = acct_copy.get("state")
            if isinstance(acct_state, str) and acct_state in dropped:
                acct_copy["state"] = SupervisorState.IDLE.value
            if clear_wakeups:
                acct_copy["scheduled_wakeup_at"] = None
            new_accounts[name] = acct_copy
        migrated["accounts"] = new_accounts
    return migrated


def _migrate_v3_to_v4(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v3 supervisor.json payload to v4 semantics (ADR-0022).

    Rewrites any ``state == "paused_weekly" | "end_of_week_push"`` to
    ``"idle"`` — both at the top level and inside every
    ``accounts[*]`` entry — and clears ``scheduled_wakeup_at`` (both
    top-level and per-account) so the next tick recomputes wakeups
    against the new curve.
    """
    migrated = _rewrite_dropped_states(payload, _DROPPED_STATES_V4, clear_wakeups=True)
    migrated["schema_version"] = 4
    return migrated


def _migrate_v4_to_v5(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v4 supervisor.json payload to v5: ``stopped`` becomes ``idle``.

    Wakeups are kept: a ``stopped`` snapshot never had one, and no other
    state changed meaning.
    """
    migrated = _rewrite_dropped_states(payload, _DROPPED_STATES_V5, clear_wakeups=False)
    migrated["schema_version"] = 5
    return migrated


def _migrate_v5_to_v6(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v5 supervisor.json payload to v6.

    v6 only adds the optional ``target_concurrency`` field, which a v5
    file lacks and so loads as ``None``. Nothing else changes meaning.
    """
    migrated = dict(payload)
    migrated["schema_version"] = 6
    return migrated


_DISPATCHABLE_STATES_V6 = frozenset({"idle", "dispatching", "slowing_down"})
"""The v6 states dispatch sent tasks through. v6 recorded no reading time,
so none of them can be shown to rest on a recent reading."""


def _clear_unread_decision(entry: dict[str, Any]) -> dict[str, Any]:
    """Rewrite one v6 state entry (top level or ``accounts[*]``) for v7."""
    migrated = dict(entry)
    state = migrated.get("state")
    if isinstance(state, str) and state in _DISPATCHABLE_STATES_V6:
        migrated["state"] = SupervisorState.NO_READING.value
        migrated["target_concurrency"] = None
        migrated["scheduled_wakeup_at"] = None
    return migrated


def _migrate_v6_to_v7(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v6 supervisor.json payload to v7: dispatchable states become ``no_reading``.

    ``since`` is kept, so a rewritten entry shows when its old state
    began. Each account leaves ``no_reading`` on its next clean reading,
    within one round-robin cycle.
    """
    migrated = _clear_unread_decision(payload)
    accounts = migrated.get("accounts")
    if isinstance(accounts, dict):
        migrated["accounts"] = {
            name: _clear_unread_decision(acct) if isinstance(acct, dict) else acct
            for name, acct in accounts.items()
        }
    migrated["schema_version"] = 7
    return migrated


def _migrate_v7_to_v8(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v7 supervisor.json payload to v8.

    v8 only adds the optional ``policy_error`` field to each account, which
    a v7 file lacks and so loads as ``None``. Nothing else changes meaning.
    """
    migrated = dict(payload)
    migrated["schema_version"] = 8
    return migrated


def _migrate_v8_to_v9(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v8 supervisor.json payload to v9.

    v9 only lets ``last_5h_util_pct`` be ``null``, top level and in each
    account; a v8 file holds an integer there, which is still valid.
    Nothing else changes meaning.
    """
    migrated = dict(payload)
    migrated["schema_version"] = 9
    return migrated


def _migrate_v9_to_v10(payload: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a v9 supervisor.json payload to v10.

    v10 adds ``recent_dispatches``, which starts empty; nothing else
    changes meaning.
    """
    migrated = dict(payload)
    migrated["schema_version"] = 10
    return migrated


def load(path: Path) -> SupervisorSnapshot | None:
    """Read a persisted snapshot, or ``None`` if the file doesn't exist.

    Raises :class:`SupervisorPersistenceError` if the file exists but
    can't be parsed — the daemon treats that as "fail loudly" rather
    than silently overwriting potentially-recoverable state.

    An older file is migrated one way (v2 → v3 → ... → v10) before
    it is validated; the module docstring describes each step.
    """
    if not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            payload = json.load(fh)
    except OSError as exc:
        raise SupervisorPersistenceError(f"failed to read {path}: {exc}") from exc
    except ValueError as exc:
        # JSONDecodeError, and the bare ValueErrors json raises for bytes that
        # are not UTF-8 and for an integer past the interpreter's digit limit.
        raise SupervisorPersistenceError(f"{path}: invalid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise SupervisorPersistenceError(f"{path}: top-level JSON must be an object")

    sv = payload.get("schema_version", SUPERVISOR_SCHEMA_VERSION)
    if sv == 2:
        payload = _migrate_v2_to_v3(payload)
        sv = 3
    if sv == 3:
        payload = _migrate_v3_to_v4(payload)
        sv = 4
    if sv == 4:
        payload = _migrate_v4_to_v5(payload)
        sv = 5
    if sv == 5:
        payload = _migrate_v5_to_v6(payload)
        sv = 6
    if sv == 6:
        payload = _migrate_v6_to_v7(payload)
        sv = 7
    if sv == 7:
        payload = _migrate_v7_to_v8(payload)
        sv = 8
    if sv == 8:
        payload = _migrate_v8_to_v9(payload)
        sv = 9
    if sv == 9:
        payload = _migrate_v9_to_v10(payload)
        sv = 10
    if sv != SUPERVISOR_SCHEMA_VERSION:
        raise SupervisorPersistenceError(
            f"{path}: schema_version={sv} does not match supported {SUPERVISOR_SCHEMA_VERSION}"
        )

    try:
        return SupervisorSnapshot.model_validate(payload)
    except ValidationError as exc:
        raise SupervisorPersistenceError(f"{path}: {exc}") from exc


def write_atomic(snapshot: SupervisorSnapshot, path: Path) -> None:
    """Atomic JSON write of the supervisor snapshot."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    payload = snapshot.model_dump(mode="json")
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=parent,
        delete=False,
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as tmp:
        json.dump(payload, tmp, indent=2, sort_keys=True, default=str)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def initial_snapshot(
    *,
    since: datetime,
    account_names: list[str] | None = None,
) -> SupervisorSnapshot:
    """Build a fresh snapshot for first-time supervisor start.

    Begins in ``NO_READING``: no account takes tasks until a clean
    reading classifies it. ``account_names`` (when provided) seeds the
    per-account state map with one entry per account, each in
    NO_READING. ``None`` (the legacy default) produces a snapshot with a
    single ``"default"`` entry, matching the v2 single-account flow.
    """
    names = account_names if account_names is not None else ["default"]
    accounts = {name: AccountState(state=SupervisorState.NO_READING, since=since) for name in names}
    return SupervisorSnapshot(
        state=SupervisorState.NO_READING,
        since=since,
        accounts=accounts,
    )


def sync_accounts(
    snapshot: SupervisorSnapshot,
    *,
    since: datetime,
    account_names: list[str],
) -> SupervisorSnapshot:
    """``snapshot`` with exactly one entry for each of ``account_names``.

    A configured account the snapshot has no entry for gets a ``NO_READING`` one, dated
    ``since``. Without it the usage source's round-robin picks that account on every tick
    (no ``last_capture_at`` to rank it by), the per-account update skips it, and the accounts
    that do have entries are never polled, so their readings go stale. An entry for an
    account that is no longer configured is dropped: it would stay in the file forever,
    and appear in ``supervisor status`` and the account listings. Every entry of an account
    that stays is kept as it is.

    With no ``account_names`` the snapshot is returned as it is.
    """
    if not account_names:
        return snapshot
    wanted = set(account_names)
    accounts = {name: acct for name, acct in snapshot.accounts.items() if name in wanted}
    for name in account_names:
        accounts.setdefault(name, AccountState(state=SupervisorState.NO_READING, since=since))
    if accounts == snapshot.accounts:
        return snapshot
    return snapshot.model_copy(update={"accounts": accounts})
