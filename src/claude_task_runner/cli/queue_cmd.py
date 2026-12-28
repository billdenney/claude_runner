"""``claude-task-runner queue`` — CLI surface skills (and operators) consume.

Skills do **not** import the Python schema directly. They invoke
``claude-task-runner queue list --json`` (etc.) and parse JSON. That
keeps the skill's Markdown brief and the boundary stable.

Subcommands:

* ``queue list``                  — list pending tasks (``todo/`` YAMLs).
* ``queue states``                — list TaskState YAMLs, optionally filtered by status.
* ``queue holds``                 — run the supervisor's task selection once, read-only:
                                    what can start now and what holds the rest.
* ``queue show ID``               — show one task's input + state + runs.
* ``queue add``                   — write a new Task YAML from CLI args.
* ``queue backfill-working-dir``  — populate ``working_dir`` on existing
                                    null-valued YAMLs from the per-queue
                                    template (ADR-0023).
* ``queue restart-fresh``         — abandon a task's current claude session
                                    so the next dispatch starts on any
                                    available account (ADR-0024 escape hatch).
* ``queue reopen``                — make a finished task dispatchable again,
                                    keeping its session so it resumes with
                                    its context instead of starting over.
* ``queue release``               — release a hold the pre-dispatch hook asked for
                                    (a review hold, or an input hold) (ADR-0042).
* ``queue forget-refusals ID``    — forget the providers that refused a task, so
                                    routing may give it to them again (ADR-0045).
* ``queue force-dispatch``        — bypass throttle gates and dispatch one task now.
* ``queue template``              — print an annotated example Task YAML
                                    (``--reference`` prints the field table).
"""

from __future__ import annotations

import json as _json
import re
import sys
import time
from collections.abc import Iterator, Mapping
from datetime import datetime
from pathlib import Path

import typer
from pydantic import ValidationError
from rich.console import Console

from claude_task_runner.backends.routing import (
    describe_request_refusal,
    is_effort_refusal,
    request_refusal,
)
from claude_task_runner.cli._helpers import (
    CWD_DEFAULT_LABEL,
    cli_console,
    literal,
    load_settings_or_exit,
    require_queue_option,
    resolve_per_queue_config,
    styled,
)
from claude_task_runner.clock import RealClock
from claude_task_runner.config.paths import TaskTemplateError, render_task_template
from claude_task_runner.config.schema import Settings
from claude_task_runner.queue.schema import DEFAULT_MODEL, Task, TaskHold, TaskState
from claude_task_runner.queue.store import (
    QueueIOError,
    QueueSchemaError,
    iter_state_files,
    list_pending_tasks,
    load_state,
    load_task,
    queue_runtime_dir,
    state_file_path,
    state_path_for,
    task_path_for,
    try_state_write_lock,
    write_state_atomic,
    write_task_atomic,
)
from claude_task_runner.runner import dispatcher as dispatcher_mod
from claude_task_runner.runner import force_dispatch as fd_mod
from claude_task_runner.runner import holds as holds_mod
from claude_task_runner.runner import orchestrator as orch_mod
from claude_task_runner.runner import readiness as readiness_mod
from claude_task_runner.runner.caps import effective_duration_cap_s
from claude_task_runner.supervisor import persistence as persist_mod
from claude_task_runner.supervisor import pidfile as pidfile_mod
from claude_task_runner.supervisor.reconcile import LIVE_WORKER_STOP_REASON

app = typer.Typer(no_args_is_help=True, rich_markup_mode=None)


_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
"""Allowed task-ID characters. Restrictive so the id can be safely used
as a filename without shell-escaping concerns."""


def _safe_load_state(path: Path) -> dict[str, object] | None:
    try:
        return load_state(path).model_dump(mode="json")
    except (QueueIOError, QueueSchemaError):
        return None


@app.command("template")
def template(
    *,
    reference: bool = typer.Option(
        False,
        "--reference",
        help="Print the field table (name/required/type/default/description) instead of an example.",
    ),
) -> None:
    """Print a complete, annotated example Task YAML.

    Redirect it into a new task file and edit in place::

        claude-task-runner queue template > todo/001-author_year_drug.yaml

    The example covers every field with inline comments (required vs optional,
    allowed values, defaults). Use ``--reference`` for the field-by-field table.
    Unknown keys are rejected by the loader, so this is the source of truth.
    """
    from claude_task_runner.queue.help import field_reference, task_template

    typer.echo(field_reference() if reference else task_template())


def _effort_error(task: Task, settings: Settings) -> str | None:
    """Why no account's backend serves what ``task`` asks for, or ``None``.

    The task schema cannot check it, since what a backend accepts lives in the
    settings (for ``claude``, ``[effort_levels]``, ADR-0010), as do the tiers
    (ADR-0046). The supervisor parks a task that fails this as ``deferred``
    instead of dispatching it. A model no backend serves at the effort gives the
    backends' own text, as before tiers; a tier or data rule gives the typed refusal.
    """
    refusal = request_refusal(task, settings)
    if refusal is None:
        return None
    if is_effort_refusal(refusal):
        return refusal.detail
    return describe_request_refusal(refusal)


def _asked_text(task: Mapping[str, object]) -> str:
    """What a task row asks for: ``model: <id>``, ``tier: <name>`` or both, or the
    default model when it names neither."""
    parts = [f"{key}: {task[key]}" for key in ("model", "tier") if task.get(key) is not None]
    return "  ".join(parts) or f"model: {DEFAULT_MODEL} (default)"


def _asked_short(task: Mapping[str, object]) -> str:
    """What a task row asks for, for ``queue list``: its model, ``tier <name>``, both,
    or the default model when it names neither."""
    model, tier = task.get("model"), task.get("tier")
    if tier is None:
        return str(model if model is not None else DEFAULT_MODEL)
    return f"tier {tier}" if model is None else f"{model}, tier {tier}"


@app.command("list")
def list_tasks(
    *,
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        help=(
            "Per-queue claude_runner.toml whose [effort_levels] each task's "
            "(model, effort) is checked against. Defaults to "
            "<queue>/claude_runner.toml when present, else the package defaults."
        ),
    ),
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
    order_by_dispatch: bool = typer.Option(
        False,
        "--order-by-dispatch",
        help=(
            "Sort tasks in the order the supervisor will dispatch them "
            "(priority high→normal→low; then the tasks the pre-dispatch hook has "
            "not turned back before those it has, least recently turned back "
            "first; then task id). Default is filename order."
        ),
    ),
) -> None:
    """List the Task YAMLs pending in ``<queue>/todo/``.

    Each parsed task's row carries ``effort_error``: ``null`` when the
    queue's ``[effort_levels]`` accepts its (model, effort) pair, else the
    reason it does not. The supervisor parks such a task as ``deferred``
    instead of dispatching it (ADR-0010).

    With ``--order-by-dispatch`` each row also has its ``dispatch_rank`` and
    ``sort_key``: the priority rank (0 high, 1 normal, 2 low), 1 when the
    pre-dispatch hook has turned the task back since a worker last started
    for it (else 0), when it last did (``null`` for 0), and the task id
    (ADR-0042).
    """
    from claude_task_runner.runner.orchestrator import (
        dispatch_sort_key,
        planned_dispatch_order,
    )

    console = cli_console()
    out: list[dict[str, object]] = []
    qd = require_queue_option(queue_dir, console, json=json)
    settings = load_settings_or_exit(
        resolve_per_queue_config(config, qd),
        console,
        json=json,
        lead="cannot load the queue's settings to check effort levels",
    )

    if order_by_dispatch:
        order_states: dict[str, TaskState | None] = {}
        ordered_tasks = planned_dispatch_order(qd, order_states)
        # Surface unparseable YAMLs separately so the JSON consumer sees them.
        ordered_ids = {t.id for t in ordered_tasks}
        for path in list_pending_tasks(qd):
            if path.stem in ordered_ids:
                continue
            try:
                load_task(path)
            except (QueueIOError, QueueSchemaError) as exc:
                out.append({"id": path.stem, "path": str(path), "error": str(exc)})
        for rank, task in enumerate(ordered_tasks, start=1):
            path = qd / "todo" / f"{task.id}.yaml"
            band, turned_back, turned_at, _id = dispatch_sort_key(task, order_states[task.id])
            out.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "model": task.model,
                    "tier": task.tier,
                    "effort": task.effort,
                    "priority": task.priority,
                    "dispatch_rank": rank,
                    "sort_key": [
                        band,
                        turned_back,
                        turned_at.isoformat() if turned_back else None,
                        task.id,
                    ],
                    "weekly_critical": task.weekly_critical,
                    "weekly_deferrable": task.weekly_deferrable,
                    "tags": task.tags,
                    "depends_on": task.depends_on,
                    "path": str(path),
                    "effort_error": _effort_error(task, settings),
                }
            )
    else:
        for path in list_pending_tasks(qd):
            try:
                task = load_task(path)
            except (QueueIOError, QueueSchemaError) as exc:
                out.append(
                    {
                        "id": path.stem,
                        "path": str(path),
                        "error": str(exc),
                    }
                )
                continue
            out.append(
                {
                    "id": task.id,
                    "title": task.title,
                    "model": task.model,
                    "tier": task.tier,
                    "effort": task.effort,
                    "priority": task.priority,
                    "weekly_critical": task.weekly_critical,
                    "weekly_deferrable": task.weekly_deferrable,
                    "tags": task.tags,
                    "depends_on": task.depends_on,
                    "path": str(path),
                    "effort_error": _effort_error(task, settings),
                }
            )

    if json:
        print(_json.dumps({"tasks": out}, default=str, indent=2))
        return

    if not out:
        console.print("[dim]No pending tasks in todo/.[/]")
        return
    for item in out:
        if "error" in item:
            console.print(literal(styled(item["id"], "red"), ": ", item["error"]))
            continue
        rank_part = (
            styled(f"#{item['dispatch_rank']:>3} ", "dim") if "dispatch_rank" in item else ""
        )
        console.print(
            literal(
                rank_part,
                styled(item["id"], "bold"),
                "  ",
                styled(
                    f"({_asked_short(item)}, {item['effort']}, priority={item['priority']})", "dim"
                ),
            )
        )
        console.print(literal("  ", item["title"]))
        if item["effort_error"] is not None:
            console.print(
                literal(f"  invalid effort: {item['effort_error']}", style="red"), soft_wrap=True
            )


def _has_no_offset(value: object) -> bool:
    """True for a ``next_eligible_at`` (an ISO string, as dumped) with no offset."""
    try:
        return datetime.fromisoformat(str(value)).utcoffset() is None
    except ValueError:
        return False


def _print_deferral(console: Console, state: dict[str, object]) -> None:
    """Print why a ``deferred`` task is parked, for ``queue states`` and ``queue show``.

    Prints nothing for any other status: a dispatch clears
    ``deferred_reason`` and ``next_eligible_at``, but a state written by an
    older runner can still carry both after the task ran. For a ``deferred`` task,
    prints ``deferred_reason`` and, when it is set, ``next_eligible_at``,
    the earliest time the supervisor tries the task again. A
    ``next_eligible_at`` with no offset is flagged: the supervisor holds the
    task until it is written in UTC with an offset. Of the runner's
    own deferrals, only a pre-dispatch hook's exit 1 (ADR-0026, with the
    ADR-0042 back-off) and a worker that could not be started set it. A
    readiness hold (ADR-0030), an effort hold (ADR-0010), a missing- or
    unmeetable-dependency hold (ADR-0036) and the hook's input hold do not,
    because their gate re-checks the task on every tick, and the hook's
    review hold waits for ``queue release``.

    Printed as written: Rich markup would drop the ``[effort_levels]`` in
    an unknown model's effort hold and raise on a ``[/]`` in a hook's
    stderr, and emoji codes would turn a ``:b:`` in a path into a symbol.
    The second and later lines of a reason are indented, so none of them
    can pass for a task's row in ``queue states``.
    """
    if state.get("status") != "deferred":
        return
    reason = state.get("deferred_reason")
    if isinstance(reason, str) and reason.strip():
        shown = "\n    ".join(reason.splitlines())
    else:
        shown = "(none recorded)"
    lines = [f"  deferred_reason: {shown}"]
    next_eligible_at = state.get("next_eligible_at")
    if next_eligible_at is not None:
        flag = (
            " (no timezone: held until it is written in UTC with an offset)"
            if _has_no_offset(next_eligible_at)
            else ""
        )
        lines.append(f"  next_eligible_at: {next_eligible_at}{flag}")
    console.print("\n".join(lines), markup=False, highlight=False, emoji=False, soft_wrap=True)


@app.command("states")
def list_states(
    *,
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    status_filter: list[str] = typer.Option(
        [],
        "--status",
        help="Only emit tasks whose status is in this list.",
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """List TaskState YAMLs, optionally filtered by status.

    Skills use ``--status awaiting_sidecar`` to find work that needs
    operator attention, ``--status running`` for in-flight, etc.

    Under each ``deferred`` task, the output without ``--json`` prints
    why it is parked (``deferred_reason``) and, when set, when the
    supervisor tries it again (``next_eligible_at``).
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    filter_set = set(status_filter)
    out: list[dict[str, object]] = []
    # Read-only: a queue whose supervisor never ran has no state directory,
    # and listing its states must not create one.
    for path in iter_state_files(qd):
        payload = _safe_load_state(path)
        if payload is None:
            out.append({"id": path.stem, "path": str(path), "error": "unparseable"})
            continue
        if filter_set and payload.get("status") not in filter_set:
            continue
        # Trim noisy fields when not in JSON mode for human readability.
        if not json:
            payload = {
                k: v
                for k, v in payload.items()
                if k
                in (
                    "task_id",
                    "status",
                    "attempts",
                    "session_id",
                    "last_started_at",
                    "last_finished_at",
                    "stop_reason",
                    "error",
                    "deferred_reason",
                    "next_eligible_at",
                )
            }
        out.append(payload)

    if json:
        print(_json.dumps({"states": out}, default=str, indent=2))
        return

    if not out:
        console.print("[dim](no matching states)[/]")
        return
    for item in out:
        status = item.get("status", "?")
        color = (
            "green"
            if status == "completed"
            else "red"
            if status in ("failed", "failed_circuit_breaker")
            else "yellow"
        )
        console.print(
            literal(
                styled(item.get("task_id", item.get("id", "?")), "bold"),
                "  ",
                styled(status, color),
            )
        )
        _print_deferral(console, item)
        if item.get("error"):
            console.print(literal("  ", styled("error:", "dim"), " ", item["error"]))


@app.command("holds")
def holds(
    *,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Per-queue claude_runner.toml."
    ),
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Show what can start now and what holds the rest.

    Runs the supervisor's own candidate selection once, read-only: no task
    is parked or un-parked, no session is cleared, and nothing is written
    or created under the queue. The tasks in flight and the account states
    are the ones ``supervisor.json`` records.

    Every task YAML in ``todo/`` lands in exactly one place: ``eligible``
    (it starts as soon as an account has a free slot), ``held`` under the
    category that holds it (``block_dispatch``, ``depends_on``,
    ``depends_on_missing``, ``depends_on_unmeetable``,
    ``unanswered_sidecar``, ``readiness_missing_file``, ``in_flight``, a
    status such as ``possibly_hung``, ...), or ``completed``.
    ``depends_on`` waits for a dependency that has not completed;
    ``depends_on_missing`` names one with no task file in ``todo/`` that
    is not completed or running, so the task does not start until its
    ``depends_on`` is fixed or that task is created;
    ``depends_on_unmeetable`` names one that exists but cannot complete:
    the task itself, a task in a dependency cycle with it, or a
    ``failed_circuit_breaker`` task.
    ``by_status`` counts the eligible by their state's status (``new`` with
    no state yet). Of the eligible, ``can_start_now`` have an account that
    takes them now, and ``waiting_for_their_account`` are held to the
    account their session runs on, which cannot take them, until
    ``affinity_ttl_s`` of idleness lets another. ``poll_interval_s`` is how
    often the supervisor runs this selection, and ``queue_cap`` the
    queue-wide cap on tasks in flight now (the warm-up cap while
    ``warming_up``), ``null`` when there is none.

    Seven holds carry their tasks' details. ``parked_workers``: the
    ``possibly_hung`` tasks parked while a worker ran unwatched (stop reason
    ``worker_still_running``), each with its ``pid``, ``started_at``,
    whether it is still ``running``, its ``duration_cap_s`` (0: none) and
    whether it has run ``past_cap``.
    ``retrying``: the ``deferred_cooldown`` tasks, each with its
    ``deferred_reason`` and ``next_eligible_at``. A task whose state no
    longer loads when these two are read (removed or rewritten since the
    selection read it) is left out of them and listed under
    ``unread_states`` with the error. So is an eligible task whose state no
    longer loads when its status is read: it stays eligible, in no
    ``by_status`` count.
    ``retries_without_timezone``: the ``next_eligible_at_without_timezone``
    tasks, each with its ``state_file`` and the ``next_eligible_at`` written
    there with no offset; each is held until that value is rewritten in
    UTC with an offset. A task whose state no longer loads when it is read
    is listed under ``unread_states`` instead.
    ``input_holds``: the ``input_hold`` tasks (the pre-dispatch hook exited
    66, ADR-0042), each with ``since``, the hook's ``reason`` and its
    ``inputs``, each a ``path`` and whether it ``exists`` as recorded; the
    supervisor releases one when a file appears, changes or disappears.
    ``review_holds``: the ``review_hold`` tasks (the hook exited 79, the
    task is not needed), each with ``since`` and the hook's ``reason``;
    only ``queue release`` releases one.
    ``missing_dependencies``: the ``depends_on_missing`` tasks, each with
    the ``missing`` ids in its ``depends_on``, in the order it lists them.
    ``unmeetable_dependencies``: the ``depends_on_unmeetable`` tasks, each
    with its ``unmeetable`` dependencies in ``depends_on`` order, each an
    ``id``, a ``cause`` (``self``, ``cycle`` or ``failed_circuit_breaker``)
    and, for ``cycle``, the index of its cycle in ``dependency_cycles``
    (else ``null``). ``dependency_cycles`` lists each such cycle once,
    every task of it, sorted, so the output grows with the queue, not with
    the square of a cycle's length.

    \b
    Exit codes:
      0  listed
      1  the queue TOML could not be read ("ok": false), which may clear up
      2  --queue is not an existing directory
     78  the queue TOML's content is wrong ("ok": false)
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    settings = load_settings_or_exit(resolve_per_queue_config(config, qd), console, json=json)
    state_path = persist_mod.supervisor_state_file(qd, settings.supervisor.state_file)
    snapshot_error: str | None = None
    try:
        snapshot = persist_mod.load(state_path)
    except persist_mod.SupervisorPersistenceError as exc:
        snapshot, snapshot_error = None, str(exc)
    now = RealClock().now()
    preview = orch_mod.preview_selection(qd, settings, snapshot=snapshot, now=now)
    held = {k: n for k, n in sorted(preview.skips.items()) if k != "completed"}
    by_status: dict[str, int] = {}
    for status in preview.eligible_statuses.values():
        by_status[status] = by_status.get(status, 0) + 1
    can_start_now = sum(1 for account in preview.routes.values() if account is not None)
    unread = [{"task_id": t, "error": error} for t, error in preview.unread_states.items()]
    parked = _parked_workers(qd, settings, preview.held.get("possibly_hung", []), now, unread)
    retrying = _retrying(qd, preview.held.get("deferred_cooldown", []), unread)
    no_timezone = _retries_without_timezone(
        qd, preview.held.get("next_eligible_at_without_timezone", []), unread
    )
    input_holds = _hook_holds(qd, preview.held.get("input_hold", []), unread)
    review_holds = _hook_holds(qd, preview.held.get("review_hold", []), unread)
    missing = sorted(preview.missing_dependencies.items())
    unmeetable = sorted(preview.unmeetable_dependencies.items())
    cycles, cycle_index = _dependency_cycles_json(unmeetable)
    payload: dict[str, object] = {
        "eligible": {
            "count": len(preview.eligible),
            "task_ids": [t.id for t in preview.eligible],
            "by_status": dict(sorted(by_status.items())),
            "can_start_now": can_start_now,
            "waiting_for_their_account": len(preview.affinity_held),
        },
        "held": held,
        "completed": preview.skips.get("completed", 0),
        "todo_tasks": len(preview.eligible) + sum(preview.skips.values()),
        "poll_interval_s": settings.usage.poll_interval_s,
        "affinity_ttl_s": settings.dispatch.affinity_ttl_seconds,
        "queue_cap": preview.queue_cap,
        "warming_up": preview.warming_up,
        "parked_workers": parked,
        "retrying": retrying,
        "retries_without_timezone": no_timezone,
        "input_holds": [_hook_hold_json(t, h) for t, h in input_holds],
        "review_holds": [_hook_hold_json(t, h) for t, h in review_holds],
        "missing_dependencies": [{"task_id": t, "missing": ids} for t, ids in missing],
        "unmeetable_dependencies": [
            {
                "task_id": t,
                "unmeetable": [
                    {
                        "id": u.id,
                        "cause": u.cause,
                        "cycle": cycle_index[u.cycle[0]] if u.cause == "cycle" else None,
                    }
                    for u in deps
                ],
            }
            for t, deps in unmeetable
        ],
        "dependency_cycles": cycles,
        "unread_states": unread,
        "supervisor_json_error": snapshot_error,
    }
    if json:
        print(_json.dumps(payload, indent=2))
        return
    console.print(
        literal(
            styled("eligible:", "bold"),
            f" {len(preview.eligible)} ({can_start_now} can start now, "
            f"{len(preview.affinity_held)} waiting for the account their session runs on)",
        )
    )
    for task in preview.eligible:
        route = preview.routes[task.id] or "no account now"
        status = preview.eligible_statuses.get(task.id, "state not read")
        console.print(literal(f"  {task.id} ({status}; {route})"))
    for category, n in held.items():
        console.print(literal(styled(f"held, {category}:", "bold"), f" {n}"))
    console.print(literal(styled("completed:", "bold"), f" {payload['completed']}"))
    cap = "none" if preview.queue_cap is None else str(preview.queue_cap)
    if preview.warming_up:
        cap += " (warm-up, until a first task completes)"
    console.print(literal(styled("queue-wide cap:", "bold"), f" {cap}"))
    console.print(
        literal(styled("selection runs every:", "bold"), f" {settings.usage.poll_interval_s:g} s")
    )
    for worker in parked:
        cap = "past its time limit" if worker["past_cap"] else "within its time limit"
        state = "still running" if worker["running"] else "exited"
        console.print(
            literal(
                styled("parked worker:", "bold"),
                f" {worker['task_id']} pid {worker['pid']} "
                f"since {worker['started_at']}, {state} ({cap})",
            )
        )
    for item in retrying:
        console.print(
            literal(
                styled(f"retries at {item['next_eligible_at']}:", "bold"),
                f" {item['task_id']}: {item['deferred_reason']}",
            )
        )
    for item in no_timezone:
        console.print(
            literal(
                styled("retry time without a timezone:", "bold"),
                f" {item['task_id']}: next_eligible_at {item['next_eligible_at']} in "
                f"{item['state_file']}; held until it is written in UTC with an offset",
            )
        )
    for task_id, hold in input_holds:
        console.print(
            literal(
                styled("input hold:", "bold"),
                f" {task_id} since {hold.since.isoformat()}, waiting for a change to "
                f"{', '.join(f.path for f in hold.inputs)}",
            )
        )
    for task_id, hold in review_holds:
        console.print(
            literal(
                styled("review hold:", "bold"),
                f" {task_id} since {hold.since.isoformat()}: {hold.reason}; release with "
                f"`claude-task-runner queue release {task_id}`",
            )
        )
    for task_id, ids in missing:
        console.print(
            literal(
                styled("missing dependency:", "bold"),
                f" {task_id} needs {', '.join(ids)} "
                "(no task file in todo/, not completed or running)",
            )
        )
    for task_id, deps in unmeetable:
        console.print(
            literal(
                styled("unmeetable dependency:", "bold"),
                f" {task_id} needs {'; '.join(u.describe() for u in deps)}",
            )
        )
    for note in unread:
        console.print(
            literal(
                f"state of {note['task_id']} not read, so not detailed above: {note['error']}",
                style="yellow",
            )
        )
    if snapshot_error:
        console.print(
            literal(
                styled("supervisor.json not read, in-flight tasks unknown:", "yellow"),
                " ",
                snapshot_error,
            )
        )


def _dependency_cycles_json(
    unmeetable: list[tuple[str, list[orch_mod.UnmeetableDependency]]],
) -> tuple[list[list[str]], dict[str, int]]:
    """Each dependency cycle in ``unmeetable`` once, in order of first
    appearance, and its index by its first task. Cycles share no task, so
    the first (smallest) task names one."""
    cycles: list[list[str]] = []
    index: dict[str, int] = {}
    for _task_id, deps in unmeetable:
        for u in deps:
            if u.cause == "cycle" and u.cycle[0] not in index:
                index[u.cycle[0]] = len(cycles)
                cycles.append(list(u.cycle))
    return cycles, index


def _held_states(
    qd: Path, tasks: list[Task], unread: list[dict[str, str]]
) -> Iterator[tuple[Task, TaskState]]:
    """Each of ``tasks`` with its state. The selector has just read every
    one; a state that no longer loads (removed or rewritten since) is left
    out and noted in ``unread``."""
    for task in tasks:
        try:
            yield task, load_state(state_file_path(qd, task.id))
        except (OSError, ValueError) as exc:
            unread.append({"task_id": task.id, "error": str(exc)})


def _parked_workers(
    qd: Path, settings: Settings, tasks: list[Task], now: datetime, unread: list[dict[str, str]]
) -> list[dict[str, object]]:
    """Of ``tasks`` (held ``possibly_hung``), those parked because a worker
    the supervisor does not watch was running: when it started, whether it
    still runs (:func:`runner.dispatcher.probe_recorded_worker`, as the
    supervisor's own passes ask) and whether it has run past the task's
    duration cap."""
    out: list[dict[str, object]] = []
    for task, state in _held_states(qd, tasks, unread):
        if state.stop_reason != LIVE_WORKER_STOP_REASON:
            continue
        started = state.last_started_at or (state.runs[-1].started_at if state.runs else None)
        cap = effective_duration_cap_s(settings.task_caps, task)
        out.append(
            {
                "task_id": task.id,
                "pid": state.pid,
                "started_at": started.isoformat() if started else None,
                "running": dispatcher_mod.probe_recorded_worker(state, qd)
                is dispatcher_mod.WorkerProbe.ALIVE,
                "duration_cap_s": cap,
                "past_cap": bool(
                    cap > 0 and started is not None and (now - started).total_seconds() > cap
                ),
            }
        )
    return out


def _retrying(qd: Path, tasks: list[Task], unread: list[dict[str, str]]) -> list[dict[str, object]]:
    """``tasks`` (held ``deferred_cooldown``) with why each was deferred
    and when the supervisor tries it again."""
    out: list[dict[str, object]] = []
    for task, state in _held_states(qd, tasks, unread):
        due = state.next_eligible_at
        out.append(
            {
                "task_id": task.id,
                "deferred_reason": state.deferred_reason,
                "next_eligible_at": due.isoformat() if due else None,
            }
        )
    return out


def _hook_holds(
    qd: Path, tasks: list[Task], unread: list[dict[str, str]]
) -> list[tuple[str, TaskHold]]:
    """``tasks`` (held ``input_hold`` or ``review_hold``), each with its hold."""
    return [
        (task.id, state.hold)
        for task, state in _held_states(qd, tasks, unread)
        if state.hold is not None
    ]


def _hook_hold_json(task_id: str, hold: TaskHold) -> dict[str, object]:
    """One of ``queue holds``' ``input_holds`` or ``review_holds``: when the
    hook asked for the hold, its reason and, for an input hold, the files."""
    row: dict[str, object] = {
        "task_id": task_id,
        "since": hold.since.isoformat(),
        "reason": hold.reason,
    }
    if hold.kind == "input":
        row["inputs"] = [{"path": f.path, "exists": f.exists} for f in hold.inputs]
    return row


def _retries_without_timezone(
    qd: Path, tasks: list[Task], unread: list[dict[str, str]]
) -> list[dict[str, object]]:
    """``tasks`` (held ``next_eligible_at_without_timezone``) with the state
    file to fix and the offsetless ``next_eligible_at`` written there."""
    out: list[dict[str, object]] = []
    for task, state in _held_states(qd, tasks, unread):
        due = state.next_eligible_at
        out.append(
            {
                "task_id": task.id,
                "state_file": str(state_file_path(qd, task.id)),
                "next_eligible_at": due.isoformat() if due else None,
            }
        )
    return out


@app.command("show")
def show_task(
    task_id: str = typer.Argument(..., help="Task ID (filename stem)."),
    *,
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Show the input YAML AND state YAML for one task.

    For a ``deferred`` task, the output without ``--json`` also prints
    ``deferred_reason`` and, when set, ``next_eligible_at``.
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    task_path = task_path_for(qd, task_id)
    state_path = state_path_for(qd, task_id)

    payload: dict[str, object] = {"task_id": task_id}
    task_obj: Task | None = None
    try:
        if task_path.exists():
            task_obj = load_task(task_path)
            payload["task"] = task_obj.model_dump(mode="json")
        else:
            payload["task"] = None
    except (QueueIOError, QueueSchemaError) as exc:
        payload["task_error"] = str(exc)

    try:
        if state_path.exists():
            payload["state"] = load_state(state_path).model_dump(mode="json")
        else:
            payload["state"] = None
    except (QueueIOError, QueueSchemaError) as exc:
        payload["state_error"] = str(exc)

    # Mechanical readiness (ADR-0030): surface which declared `requires`
    # elements are unmet so an operator can see why a task is not being
    # selected — without reading state or grepping logs. Evaluated live.
    if task_obj is not None and task_obj.requires:
        unmet = readiness_mod.unmet_requirements(task_obj, qd)
        payload["readiness"] = {
            "required": len(task_obj.requires),
            "satisfied": len(task_obj.requires) - len(unmet),
            "unmet": unmet,
        }

    if json:
        print(_json.dumps(payload, default=str, indent=2))
        return

    console.print(literal(styled(task_id, "bold")))
    task_payload = payload.get("task")
    if isinstance(task_payload, dict):
        console.print(literal("  title: ", task_payload.get("title")))
        console.print(
            literal(f"  {_asked_text(task_payload)}  effort: {task_payload.get('effort')}")
        )
    if "task_error" in payload:
        console.print(literal("  ", styled("task error:", "red"), " ", payload["task_error"]))
    state_payload = payload.get("state")
    if isinstance(state_payload, dict):
        console.print(
            literal(
                f"  status: {state_payload.get('status')}  "
                f"attempts: {state_payload.get('attempts')}"
            )
        )
        console.print(literal("  session_id: ", state_payload.get("session_id")))
        _print_deferral(console, state_payload)
    if "state_error" in payload:
        console.print(literal("  ", styled("state error:", "red"), " ", payload["state_error"]))
    readiness = payload.get("readiness")
    if isinstance(readiness, dict):
        satisfied = readiness["satisfied"]
        required = readiness["required"]
        colour = "green" if satisfied == required else "yellow"
        console.print(literal("  requires: ", styled(f"{satisfied}/{required} satisfied", colour)))
        for reason in readiness.get("unmet", []):
            console.print(literal("    ", styled("✗", "yellow"), " ", reason))


@app.command("add")
def add_task(
    *,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Per-queue claude_runner.toml."
    ),
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    task_id: str = typer.Option(..., "--id", help="Task identifier."),
    title: str = typer.Option(..., "--title", help="Short task title."),
    prompt_file: Path | None = typer.Option(None, "--prompt-file", help="Read prompt from a file."),
    prompt: str | None = typer.Option(
        None,
        "--prompt",
        help="Inline prompt (use --prompt-file for long content).",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        help=(
            "Model identifier. Left out, the task's --tier, else [queue].default_tier, "
            "else claude-opus-5-5 decides; [queue].model_as_tier may map a model to a "
            "tier unless --pin-model is given."
        ),
    ),
    tier: str | None = typer.Option(
        None,
        "--tier",
        help="Level of model to ask for: a [model_tiers.<name>] of the queue (ADR-0046).",
    ),
    pin_model: bool = typer.Option(
        False,
        "--pin-model",
        help="Run exactly --model, never a tier's row in its place.",
    ),
    data_rule: list[str] = typer.Option(
        [],
        "--data-rule",
        help=(
            "A [data_rules.<name>] that governs the prompt (repeat for several). "
            "Left out: [queue].default_data_rule, else anthropic only."
        ),
    ),
    effort: str = typer.Option("medium", "--effort", help="Effort level (validated per model)."),
    priority: str = typer.Option("normal", "--priority", help="low | normal | high"),
    allowed_tools: list[str] = typer.Option(
        [], "--allowed-tool", help="Repeat for each tool. e.g. Read, Write."
    ),
    tag: list[str] = typer.Option([], "--tag", help="Free-form tag (repeat for multiple)."),
    weekly_critical: bool = typer.Option(
        False,
        "--weekly-critical",
        help="Dispatch first to ensure completion this week.",
    ),
    add_dir: list[Path] = typer.Option(
        [],
        "--add-dir",
        help=(
            "Absolute directory the dispatched claude subprocess should be "
            "allowed to read/write outside its cwd. Repeat for multiple dirs. "
            "The queue dir is always added automatically; use this only for "
            "extra paths (e.g. a sibling repo, a shared data tree)."
        ),
    ),
    working_dir: Path | None = typer.Option(
        None,
        "--working-dir",
        help=(
            "Explicit cwd the dispatched task runs in (and the value the "
            "pre-dispatch hook receives as $TASK_WORKING_DIR). Overrides "
            "any [queue].working_dir_template in the per-queue config. "
            "Use --no-working-dir to force null when a template is set "
            "but this particular task shouldn't have a working_dir."
        ),
    ),
    no_working_dir: bool = typer.Option(
        False,
        "--no-working-dir",
        help=(
            "Force working_dir to null even when [queue].working_dir_template "
            "is configured. Useful for tasks that legitimately don't need "
            "a worktree (e.g. queue-wide categorization shards)."
        ),
    ),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Allow overwriting an existing task YAML."
    ),
) -> None:
    """Add a new Task YAML to ``<queue>/todo/<id>.yaml``.

    Skills (``/runner-add-task``) drive this with operator answers.
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console)
    settings = load_settings_or_exit(resolve_per_queue_config(config, qd), console)

    if not _ID_RE.match(task_id):
        console.print(
            literal(
                styled("invalid task id:", "bold red"), f" {task_id!r} (allowed: {_ID_RE.pattern})"
            )
        )
        raise typer.Exit(code=2)

    if priority not in ("low", "normal", "high"):
        console.print(literal(styled("invalid priority:", "bold red"), f" {priority!r}"))
        raise typer.Exit(code=2)

    if prompt is None and prompt_file is None:
        console.print("[bold red]must supply --prompt or --prompt-file[/]")
        raise typer.Exit(code=2)
    if prompt is not None and prompt_file is not None:
        console.print("[bold red]give either --prompt OR --prompt-file, not both[/]")
        raise typer.Exit(code=2)

    prompt_text = prompt
    if prompt_file is not None:
        try:
            prompt_text = prompt_file.read_text()
        except OSError as exc:
            console.print(literal(styled("read failed:", "bold red"), " ", exc))
            raise typer.Exit(code=2) from exc

    if pin_model and model is None:
        console.print("[bold red]--pin-model needs --model[/]")
        raise typer.Exit(code=2)

    target = task_path_for(qd, task_id)
    if target.exists() and not overwrite:
        console.print(literal(styled("task already exists:", "bold red"), " ", target))
        raise typer.Exit(code=2)

    # Validate each --add-dir: warn (don't fail) on missing entries so the
    # operator can still queue a task whose dependencies will materialize
    # later (e.g. a worktree the pre-dispatch hook creates).
    for d in add_dir:
        if not d.is_dir():
            console.print(
                literal(
                    styled("warning:", "yellow"), f" --add-dir {d} is not an existing directory"
                )
            )

    # Resolve the task's working_dir.
    #
    # Precedence (highest first):
    #   1. --no-working-dir       — force null even when a template is set.
    #   2. --working-dir <path>   — explicit value wins over the template.
    #   3. [queue].working_dir_template — substitute {task_id} and use.
    #   4. None                   — preserve historical behavior.
    #
    # Operators with a pre-dispatch hook that depends on working_dir (e.g.
    # the nlmixr2lib popPK ingestion worktree hook) configure the template
    # so each new task gets a sensible default without per-call typing.
    if no_working_dir and working_dir is not None:
        console.print("[bold red]give either --working-dir OR --no-working-dir, not both[/]")
        raise typer.Exit(code=2)

    if no_working_dir:
        resolved_working_dir: Path | None = None
    elif working_dir is not None:
        resolved_working_dir = working_dir
    else:
        try:
            resolved_working_dir = render_task_template(
                settings.queue.working_dir_template, task_id, "[queue].working_dir_template"
            )
        except TaskTemplateError as exc:
            console.print(literal(exc, style="bold red"))
            raise typer.Exit(code=2) from exc

    try:
        task = Task(
            id=task_id,
            title=title,
            prompt=prompt_text or "",
            working_dir=resolved_working_dir,
            model=model,
            tier=tier,
            pin_model=pin_model,
            data_rules=list(data_rule),
            effort=effort,
            priority=priority,
            allowed_tools=list(allowed_tools),
            tags=list(tag),
            weekly_critical=weekly_critical,
            additional_dirs=list(add_dir),
        )
    except ValidationError as exc:
        console.print(literal(styled("invalid task:", "bold red"), " ", exc))
        raise typer.Exit(code=2) from exc

    refusal = request_refusal(task, settings)
    if refusal is not None:
        # No markup: Rich would swallow the "[effort_levels]" in the message
        # as a style tag.
        console.print(
            describe_request_refusal(refusal),
            style="bold red",
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=2)

    try:
        write_task_atomic(task, target)
    except QueueIOError as exc:
        console.print(literal(styled("write failed:", "bold red"), " ", exc))
        raise typer.Exit(code=2) from exc

    console.print(literal(f"wrote {target}", style="green"))
    sys.stdout.flush()


@app.command("backfill-working-dir")
def backfill_working_dir(
    *,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Per-queue claude_runner.toml."
    ),
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would change without writing.",
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Fill in a null ``working_dir`` on ``todo/`` tasks.

    Idempotent: skips any task whose ``working_dir`` is already set
    (regardless of whether the current value matches the template).
    Reads the per-queue ``[queue].working_dir_template`` and substitutes
    ``{task_id}`` per task; refuses to run when the template is unset
    (there is nothing to apply).

    Authoring history: this command exists because operators repeatedly
    forgot to set ``working_dir`` on hand-edited tasks (or queued tasks
    before the template was configured) and the pre-dispatch hook then
    short-circuited at runtime, costing dispatch attempts. Backfilling
    upfront catches the omission once. See ADR-0023.
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    settings = load_settings_or_exit(resolve_per_queue_config(config, qd), console, json=json)

    template = settings.queue.working_dir_template
    if not template.strip():
        msg = (
            "[queue].working_dir_template is not set; nothing to backfill. "
            "Configure it in the per-queue claude_runner.toml before running this command."
        )
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(msg, style="bold red"))
        raise typer.Exit(code=2)

    updated: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for path in list_pending_tasks(qd):
        try:
            task = load_task(path)
        except (QueueIOError, QueueSchemaError) as exc:
            errors.append({"id": path.stem, "path": str(path), "error": str(exc)})
            continue
        if task.working_dir is not None:
            skipped.append(
                {
                    "id": task.id,
                    "path": str(path),
                    "reason": "working_dir already set",
                    "working_dir": str(task.working_dir),
                }
            )
            continue
        try:
            new_dir = render_task_template(template, task.id, "[queue].working_dir_template")
        except TaskTemplateError as exc:
            errors.append({"id": task.id, "path": str(path), "error": str(exc)})
            continue
        if new_dir is None:
            # Template stripped to empty after substitution — treat as
            # "no value." We only get here if the template was non-empty
            # whitespace, which the outer guard already rejected, but
            # keep the branch defensive.
            skipped.append({"id": task.id, "path": str(path), "reason": "template rendered empty"})
            continue
        if dry_run:
            updated.append({"id": task.id, "path": str(path), "working_dir": str(new_dir)})
            continue
        new_task = task.model_copy(update={"working_dir": new_dir})
        try:
            write_task_atomic(new_task, path)
        except QueueIOError as exc:
            errors.append({"id": task.id, "path": str(path), "error": str(exc)})
            continue
        updated.append({"id": task.id, "path": str(path), "working_dir": str(new_dir)})

    payload = {
        "ok": not errors,
        "dry_run": dry_run,
        "template": template,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
    }
    if json:
        print(_json.dumps(payload, indent=2))
    else:
        verb = "would update" if dry_run else "updated"
        console.print(
            literal(styled(f"{verb} {len(updated)} task(s)", "green"), f"; skipped {len(skipped)}")
        )
        for u in updated:
            console.print(literal("  ", styled(u["id"], "bold"), f"  -> {u['working_dir']}"))
        if errors:
            console.print(literal(f"{len(errors)} error(s):", style="bold red"))
            for e in errors:
                console.print(literal("  ", styled(e["id"], "red"), ": ", e["error"]))
    if errors:
        raise typer.Exit(code=1)


def _supervisor_is_alive(queue_dir: Path) -> bool:
    pid_path = queue_dir / ".claude_task_runner" / "supervisor.pid"
    pid = pidfile_mod.read_existing_pid(pid_path)
    return pid is not None and pidfile_mod.is_pid_alive(pid)


# Statuses in which no worker owns the task, so its state file is safe to
# rewrite. A live worker (``running``, ``possibly_hung``) rewrites the whole
# file, session fields included, when it finishes. An allow-list, so a new
# status is refused until it is classified.
# Terminal statuses `reopen` can bring back. `failed_circuit_breaker` is
# deliberately absent: reopening it leaves the consecutive-failure count that
# tripped the breaker, so it would trip again on the next attempt.
_REOPEN_TERMINAL = frozenset({"completed", "failed"})

# Statuses that are already dispatchable or waiting on something: reopening
# them changes nothing, so the command reports a noop rather than editing.
_REOPEN_NOOP = frozenset({"pending", "deferred", "awaiting_sidecar", "weekly_paused"})


_RESTART_FRESH_ALLOWED = frozenset(
    {
        "pending",
        "awaiting_sidecar",
        "deferred",
        "completed",
        "failed",
        "failed_circuit_breaker",
        "weekly_paused",
    }
)


@app.command("restart-fresh")
def restart_fresh(
    task_id: str = typer.Argument(..., help="Task id whose session to abandon."),
    *,
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Clear a task's ``session_id`` so it starts fresh.

    Escape hatch for ADR-0024 session affinity: when a task's affined
    account is stuck (weekly-throttled, paused, or removed from
    ``[[accounts]]``), the orchestrator refuses to dispatch the task on
    a different account because resuming the session under a different
    ``CLAUDE_CONFIG_DIR`` produces ``No conversation found with session
    ID: …``. ``restart-fresh`` nulls both ``session_id`` and
    ``session_account`` on the state YAML. The next dispatch picks
    whichever account ``choose_account`` selects normally, creates a
    fresh session, and continues from the original task prompt
    (cached context is lost — that's the trade-off).

    Exits non-zero if the task has no state YAML, the YAML cannot be
    parsed, or the task is ``running`` or ``possibly_hung``: its worker
    may still be alive, and it writes its own state, session included,
    when it finishes, which would undo the change.

    The state is read and written under its lock
    (:func:`queue.store.state_write_lock`). When another writer holds it,
    the command exits 2 and changes nothing.

    Idempotent: a task without a session_id is left unchanged (the
    command reports ``noop=True`` so scripts can branch).
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    state_path = state_path_for(qd, task_id)
    if not state_path.exists():
        msg = f"no state YAML for task {task_id!r}: {state_path}"
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(msg, style="bold red"))
        raise typer.Exit(code=2)
    with try_state_write_lock(state_path) as lock_exc:
        if lock_exc is not None:
            msg = _lock_refused(task_id, lock_exc)
            if json:
                print(_json.dumps({"ok": False, "error": msg}))
            else:
                console.print(literal(msg, style="bold red"))
            raise typer.Exit(code=2)
        try:
            state = load_state(state_path)
        except (QueueIOError, QueueSchemaError) as exc:
            msg = f"cannot parse state YAML {state_path}: {exc}"
            if json:
                print(_json.dumps({"ok": False, "error": msg}))
            else:
                console.print(literal(msg, style="bold red"))
            raise typer.Exit(code=2) from exc

        if state.status not in _RESTART_FRESH_ALLOWED:
            msg = (
                f"task {task_id!r} is {state.status}: its worker may still be running and "
                "would write its session back when it finishes. Wait for it to finish "
                "(`supervisor drain` waits for running tasks) or SIGTERM its pid, then "
                "re-run restart-fresh."
            )
            if json:
                print(_json.dumps({"ok": False, "error": msg}))
            else:
                console.print(literal(msg, style="bold red"))
            raise typer.Exit(code=2)

        if state.session_id is None and state.session_account is None:
            if json:
                print(
                    _json.dumps(
                        {
                            "ok": True,
                            "noop": True,
                            "task_id": task_id,
                            "reason": "no session to clear",
                        }
                    )
                )
            else:
                console.print(
                    literal(f"task {task_id} has no active session; nothing to clear.", style="dim")
                )
            return

        prior_session = state.session_id
        prior_account = state.session_account
        write_state_atomic(state.without_session(), state_path)
    if json:
        print(
            _json.dumps(
                {
                    "ok": True,
                    "noop": False,
                    "task_id": task_id,
                    "cleared_session_id": prior_session,
                    "cleared_session_account": prior_account,
                }
            )
        )
    else:
        console.print(
            literal(
                styled(f"cleared session for task {task_id}:", "green"),
                f" session_id={prior_session!r}, session_account={prior_account!r}. "
                "Next dispatch starts fresh on any available account.",
            )
        )


@app.command("reopen")
def reopen(
    task_id: str = typer.Argument(..., help="Task id to make dispatchable again."),
    *,
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Make a finished task dispatchable again.

    Its session is kept, so the task resumes rather than starting over. The
    counterpart of ``restart-fresh``. Where that one abandons the session
    so the task starts over from its prompt, ``reopen`` keeps ``session_id``
    and ``session_account``, so the next dispatch resumes the task's own
    session and its context comes back with it. Use it to send work back to the
    task that did it: a conflict only its author can resolve, a review comment
    that needs the reasoning behind the change, a branch that needs one more
    commit.

    ``status`` goes back to ``pending`` and the fields describing the finished
    attempt are cleared (``stop_reason``, ``error``, ``hold``,
    ``next_eligible_at``, ``deferred_reason``). ``attempts`` and ``runs`` are
    kept, so the history of the task is not rewritten.

    Dispatch is the supervisor's as usual: reopening does not jump the queue.
    Pair it with ``force-dispatch`` to run the task next.

    Exits non-zero when:

    \b
    * the task has no state YAML, or it cannot be parsed;
    * its Task YAML is gone from ``todo/`` — there would be nothing to
      dispatch, which is the state of a task already filed to ``done/``;
    * its status is ``running`` or ``possibly_hung``: a worker may still be
      alive and writes its own state when it finishes, which would undo this;
    * its status is ``failed_circuit_breaker``. Reopening leaves the
      consecutive-failure count that tripped the breaker, so the next attempt
      would trip it again. Clear the cause first;
    * another writer holds the state lock, in which case nothing is changed.

    A task that is already dispatchable or already waiting (``pending``,
    ``deferred``, ``awaiting_sidecar``, ``weekly_paused``) is left unchanged
    and reported as ``noop=True``, so scripts can branch.

    The state is read and written under its lock
    (:func:`queue.store.state_write_lock`).
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)

    def _fail(msg: str) -> None:
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(msg, style="bold red"))
        raise typer.Exit(code=2)

    state_path = state_path_for(qd, task_id)
    if not state_path.exists():
        _fail(f"no state YAML for task {task_id!r}: {state_path}")

    task_path = task_path_for(qd, task_id)
    if not task_path.exists():
        _fail(
            f"no Task YAML for task {task_id!r}: {task_path}. Reopening its state would "
            "leave nothing for the supervisor to dispatch. Move the Task YAML back into "
            "todo/ first (a finished task is usually filed under done/)."
        )

    with try_state_write_lock(state_path) as lock_exc:
        if lock_exc is not None:
            _fail(_lock_refused(task_id, lock_exc))
        try:
            state = load_state(state_path)
        except (QueueIOError, QueueSchemaError) as exc:
            msg = f"cannot parse state YAML {state_path}: {exc}"
            if json:
                print(_json.dumps({"ok": False, "error": msg}))
            else:
                console.print(literal(msg, style="bold red"))
            raise typer.Exit(code=2) from exc

        if state.status == "failed_circuit_breaker":
            _fail(
                f"task {task_id!r} is failed_circuit_breaker: reopening keeps the "
                "consecutive-failure count that tripped the breaker, so the next attempt "
                "would trip it again. Fix what is failing first; `queue forget-refusals` "
                "clears recorded provider refusals, and `restart-fresh` abandons the "
                "session if the session itself is the problem."
            )

        if state.status not in _REOPEN_TERMINAL and state.status not in _REOPEN_NOOP:
            _fail(
                f"task {task_id!r} is {state.status}: its worker may still be running and "
                "writes its own state when it finishes, which would undo this. Wait for it "
                "(`supervisor drain` waits for running tasks) or SIGTERM its pid, then "
                "re-run reopen."
            )

        if state.status in _REOPEN_NOOP:
            if json:
                print(
                    _json.dumps(
                        {
                            "ok": True,
                            "noop": True,
                            "task_id": task_id,
                            "status": state.status,
                            "reason": "already dispatchable or waiting",
                        }
                    )
                )
            else:
                console.print(
                    literal(
                        f"task {task_id} is {state.status}; already dispatchable or "
                        "waiting, nothing to reopen.",
                        style="dim",
                    )
                )
            return

        prior_status = state.status
        write_state_atomic(state.reopened(), state_path)

    resumes = state.session_id is not None
    if json:
        print(
            _json.dumps(
                {
                    "ok": True,
                    "noop": False,
                    "task_id": task_id,
                    "previous_status": prior_status,
                    "status": "pending",
                    "session_id": state.session_id,
                    "resumes_session": resumes,
                }
            )
        )
    else:
        tail = (
            f"Next dispatch resumes session {state.session_id}."
            if resumes
            else "It has no session to resume, so the next dispatch starts from the task prompt."
        )
        console.print(
            literal(
                styled(f"reopened task {task_id}:", "green"),
                f" {prior_status} -> pending. {tail}",
            )
        )


def _lock_refused(task_id: str, exc: Exception) -> str:
    """The error of a command that could not lock ``task_id``'s state
    (:func:`queue.store.state_write_lock`), with the lock's own message."""
    return (
        f"cannot lock the state of task {task_id!r}: {exc}. Another writer (the "
        "supervisor, or another queue command) holds it; nothing was changed. Run "
        "the command again."
    )


def _release_error(msg: str, *, json: bool, console: Console, code: int = 1) -> typer.Exit:
    """Print ``msg`` as ``queue release``'s error and return the exit to raise."""
    if json:
        print(_json.dumps({"ok": False, "error": msg}))
    else:
        console.print(literal(msg, style="bold red"), soft_wrap=True)
    return typer.Exit(code=code)


@app.command("forget-refusals")
def forget_refusals(
    task_id: str = typer.Argument(..., help="Task id whose provider refusals to forget."),
    *,
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Forget every provider refusal recorded for a task.

    A provider whose content filter blocked a task is recorded on its state
    (ADR-0045, update of 2026-12-18), and routing then gives the task to no account
    with that backend, quota pool and model. Run this once the prompt has changed,
    or to let the task try those providers again. A task deferred because every
    provider it can reach refused it (``no backend can serve this task``) is released
    by the supervisor at its next check, once some account may take it.

    \b
    Exit codes:
      0  forgotten, or the task has none (reported as a no-op)
      1  the task has no state, or its state does not load
      2  --queue is not an existing directory, another writer holds the task's state
         lock, or the task is running or possibly_hung (its worker writes its state,
         refusals included, when it finishes); nothing changed
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    path = state_file_path(qd, task_id)
    if not path.exists():
        raise _release_error(f"no state for task {task_id!r} ({path})", json=json, console=console)
    with try_state_write_lock(path) as lock_exc:
        if lock_exc is not None:
            raise _release_error(
                _lock_refused(task_id, lock_exc), json=json, console=console, code=2
            )
        try:
            state = load_state(path)
        except (QueueIOError, QueueSchemaError) as exc:
            raise _release_error(
                f"cannot read the state of task {task_id!r}: {exc}", json=json, console=console
            ) from exc
        if state.status not in _RESTART_FRESH_ALLOWED:
            raise _release_error(
                f"task {task_id!r} is {state.status}: its worker may still be running and "
                "would write its refusals back when it finishes. Wait for it to finish, "
                "then run forget-refusals again.",
                json=json,
                console=console,
                code=2,
            )
        forgotten = [r.describe() for r in state.provider_refusals]
        if forgotten:
            write_state_atomic(state.model_copy(update={"provider_refusals": []}), path)
    if json:
        print(
            _json.dumps(
                {"ok": True, "noop": not forgotten, "task_id": task_id, "forgotten": forgotten}
            )
        )
    elif not forgotten:
        console.print(literal(f"task {task_id} has no provider refusals.", style="dim"))
    else:
        console.print(
            literal(
                styled(f"forgot {len(forgotten)} provider refusal(s) of task {task_id}:", "green"),
                " " + "; ".join(forgotten),
            ),
            soft_wrap=True,
        )


@app.command("release")
def release(
    task_id: str = typer.Argument(..., help="Task id whose hold to release."),
    *,
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Release a task's input or review hold.

    Both are holds the pre-dispatch hook asked for (ADR-0042). A review hold (the hook exited 79: the task is not needed) is never
    released by the runner: review the task, then either remove its YAML
    from ``todo/`` or run this to let it dispatch again. An input hold (the
    hook exited 66: blocked on input files) is released by the supervisor
    when a file it named appears, changes or disappears; run this when the
    blocker cleared some other way, say a register row closed without the
    file changing. The task goes back to ``pending`` and the hook runs again
    at its next dispatch, so a hold that still applies comes back.

    \b
    Exit codes:
      0  released
      1  the task has no state, its state does not load, or it is not on a
         hold the hook asked for (its status and reason are printed)
      2  --queue is not an existing directory, or another writer holds the
         task's state lock (nothing changed; run it again)
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    path = state_file_path(qd, task_id)
    if not path.exists():
        raise _release_error(
            f"no state for task {task_id!r} ({path}), so there is no hold to release",
            json=json,
            console=console,
        )
    with try_state_write_lock(path) as lock_exc:
        if lock_exc is not None:
            raise _release_error(
                _lock_refused(task_id, lock_exc), json=json, console=console, code=2
            )
        try:
            state = load_state(path)
        except (QueueIOError, QueueSchemaError) as exc:
            raise _release_error(
                f"cannot read the state of task {task_id!r}: {exc}", json=json, console=console
            ) from exc
        if not holds_mod.is_held(state):
            raise _release_error(
                f"task {task_id!r} is not on a hold the pre-dispatch hook asked for "
                f"(status {state.status}, reason: {state.deferred_reason or 'none'}); "
                "nothing released",
                json=json,
                console=console,
            )
        assert state.hold is not None
        kind = state.hold.kind
        write_state_atomic(holds_mod.released(state), path)
    if json:
        print(_json.dumps({"ok": True, "task_id": task_id, "released": kind}))
    else:
        console.print(
            literal(
                styled(f"released the {kind} hold of task {task_id}:", "green"),
                " it is pending again, and the pre-dispatch hook runs at its next dispatch.",
            ),
            soft_wrap=True,
        )


@app.command("force-dispatch")
def force_dispatch(
    task_id: str = typer.Argument(..., help="Task id (filename stem) to dispatch."),
    *,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="Per-queue claude_runner.toml."
    ),
    queue_dir: Path = typer.Option(
        Path.cwd, "--queue", help="Queue directory.", show_default=CWD_DEFAULT_LABEL
    ),
    over_limit: bool = typer.Option(
        False,
        "--over-limit",
        help=(
            "Allow exceeding the queue's concurrency ceiling for this one "
            "dispatch. Without this flag the supervisor waits for a free slot "
            "before honouring the request."
        ),
    ),
    allow_live_worker: bool = typer.Option(
        False,
        "--allow-live-worker",
        help=(
            "Dispatch a pending, failed or deferred task (or one with no state yet) "
            "even though a worker of it is still running, one no state records (found "
            "writing the task's stream log). "
            "Without this flag the command refuses: a second worker in the task's "
            "worktree corrupts its branch. A task parked with its worker "
            "(possibly_hung, worker_still_running) is refused either way."
        ),
    ),
    wait_seconds: float = typer.Option(
        60.0,
        "--wait-seconds",
        help=(
            "When the supervisor is running, poll up to this many seconds for "
            "the task to enter `running` status before returning. 0 = don't wait."
        ),
    ),
    json: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Bypass throttle and priority; run ``task_id`` next.

    Use when an operator needs a single high-priority task to run NOW
    even though the supervisor is in ``throttled_5h`` or ``throttled_weekly``.

    Behavior depends on whether the supervisor is running:

    \b
    * **Supervisor running.** Writes a request file under
      ``<queue>/.claude_task_runner/force_dispatch/<task_id>.req``;
      the supervisor consumes it on the next tick (typically <30 s).
      Without ``--over-limit`` the supervisor declines while the queue's
      concurrency ceiling is reached and the request file persists
      for a later tick. It deletes the file when it dispatches the task,
      and when it drops a request whose task it can no longer dispatch,
      logging a WARNING. The pre-dispatch hook runs as normal.
    * **Supervisor not running.** Runs the dispatch in-process and
      blocks until the attempt finishes. ``--over-limit`` is implied
      (no in-flight slots to conflict with) and ignored.

    A ``deferred`` task can be forced, skipping its cooldown: once the
    cause of ``cannot start the worker: ...`` is fixed, say. When the
    worker still cannot be started, both paths print why.

    Exits non-zero if the task YAML is missing from ``todo/``, if its
    current status is not dispatchable (``running``,
    ``awaiting_sidecar``, ``completed``, ``failed_circuit_breaker``,
    ``weekly_paused``), if a worker of the task is still running (its
    recorded pid, or a process writing its stream log) and
    ``--allow-live-worker`` is not given, if the queue's ``[effort_levels]`` rejects its
    (model, effort) pair, if one of its ``requires`` elements is unmet
    (ADR-0030), or if the pre-dispatch hook fails during the synchronous
    path. The synchronous path also exits non-zero when the dispatch loop
    fails and the worker cannot be stopped: the task is then parked
    ``possibly_hung`` with that worker on record.
    """
    console = cli_console()
    qd = require_queue_option(queue_dir, console, json=json)
    settings = load_settings_or_exit(resolve_per_queue_config(config, qd), console, json=json)
    queue_runtime_dir(qd)

    task_path = task_path_for(qd, task_id)
    if not task_path.exists():
        msg = f"task YAML not in todo/: {task_path}"
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(msg, style="bold red"))
        raise typer.Exit(code=2)
    try:
        task = load_task(task_path)
    except (QueueIOError, QueueSchemaError) as exc:
        msg = f"task YAML invalid: {exc}"
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(msg, style="bold red"))
        raise typer.Exit(code=2) from exc

    # A state file that cannot be read is not "no state": the task may be completed or have a
    # worker, and a request written for it would be dropped by the supervisor, which refuses
    # the same file. Both paths refuse it here, with the synchronous path's own message.
    try:
        current_state = fd_mod.load_state_or_none(qd, task_id)
    except fd_mod.ForceDispatchError as exc:
        msg = str(exc)
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(styled("force-dispatch failed:", "bold red"), " ", msg))
        raise typer.Exit(code=2) from exc
    current_status = current_state.status if current_state is not None else None
    if current_state is not None and dispatcher_mod.is_parked_live_worker(current_state):
        msg = fd_mod.parked_worker_message(current_state)
        if json:
            print(_json.dumps({"ok": False, "error": msg, "pid": current_state.pid}))
        else:
            console.print(
                msg, style="bold red", markup=False, emoji=False, highlight=False, soft_wrap=True
            )
        raise typer.Exit(code=2)
    if current_status not in fd_mod.FORCE_DISPATCHABLE:
        msg = f"task {task_id} status={current_status!r} is not dispatchable"
        if json:
            print(_json.dumps({"ok": False, "error": msg, "status": current_status}))
        else:
            console.print(literal(msg, style="bold red"))
        raise typer.Exit(code=2)

    live = fd_mod.live_worker_of(qd, task_id, current_state)
    if live is not None and not allow_live_worker:
        msg = fd_mod.live_worker_message(live)
        if json:
            print(_json.dumps({"ok": False, "error": msg, "pid": live.pid}))
        else:
            console.print(
                msg, style="bold red", markup=False, emoji=False, highlight=False, soft_wrap=True
            )
        raise typer.Exit(code=2)

    # ADR-0010. Checked here as well as by both force paths so that, with a
    # supervisor running, the operator hears about it now instead of the
    # supervisor quietly dropping the request on its next tick.
    effort_error = _effort_error(task, settings)
    if effort_error is not None:
        msg = f"task {task_id} has an invalid effort: {effort_error}"
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(
                msg, style="bold red", markup=False, emoji=False, highlight=False, soft_wrap=True
            )
        raise typer.Exit(code=2)

    # ADR-0030, checked here for the same reason: both force paths refuse a
    # task with an unmet `requires` element.
    unmet = readiness_mod.unmet_requirements(task, qd)
    if unmet:
        msg = f"task {task_id} has {len(unmet)} unmet readiness requirement(s): {'; '.join(unmet)}"
        if json:
            print(_json.dumps({"ok": False, "error": msg, "unmet": unmet}))
        else:
            console.print(
                msg, style="bold red", markup=False, emoji=False, highlight=False, soft_wrap=True
            )
        raise typer.Exit(code=2)

    if _supervisor_is_alive(qd):
        requested_at = RealClock().now()
        path = fd_mod.write_request(
            qd, task_id, allow_over_limit=over_limit, allow_live_worker=allow_live_worker
        )
        if not json:
            console.print(
                literal(
                    styled("request written:", "green"),
                    f" {path}\n",
                    styled(
                        "supervisor will pick it up on the next tick "
                        f"(allow_over_limit={over_limit}).",
                        "dim",
                    ),
                )
            )
        picked_up = _poll_until_running(qd, task_id, wait_seconds)
        not_started = (
            None if picked_up else fd_mod.unstarted_reason(qd, task_id, since=requested_at)
        )
        payload = {
            "ok": True,
            "mode": "supervised",
            "request_path": str(path),
            "running": picked_up,
            "allow_over_limit": over_limit,
            "deferred_reason": not_started,
        }
        if json:
            print(_json.dumps(payload))
        elif picked_up:
            console.print(literal(f"task {task_id} entered `running` status.", style="green"))
        elif wait_seconds > 0:
            # The supervisor deletes the request both when it dispatches the
            # task and when it drops the request, so only a file still on
            # disk means the request is waiting.
            if not_started is not None:
                msg = (
                    f"task {task_id} was dispatched, but its worker could not be "
                    f"started, so it is deferred again: {not_started}. Fix that, then "
                    "force-dispatch it again; the supervisor also retries it once its "
                    "cooldown has passed."
                )
            elif path.exists():
                msg = (
                    f"task {task_id} still not running after {wait_seconds}s — "
                    "the queue's concurrency ceiling may be full. The request "
                    "file persists; the task will dispatch on the next free slot."
                )
            else:
                msg = (
                    f"task {task_id} still not running after {wait_seconds}s, and "
                    "its request file is gone: the supervisor either dispatched the "
                    "task (its pre-dispatch hook may still be running, or may have "
                    "deferred it) or dropped the request, logging a WARNING that says "
                    f"why. Check `queue show {task_id}`."
                )
            console.print(
                msg, style="yellow", markup=False, emoji=False, highlight=False, soft_wrap=True
            )
        return

    # No supervisor running: do it inline. No race possible.
    try:
        new_state = fd_mod.dispatch_synchronously(
            task_id=task_id,
            queue_dir=qd,
            settings=settings,
            clock=RealClock(),
            claude_executable=settings.claude.executable,
            allow_live_worker=allow_live_worker,
        )
    except (fd_mod.ForceDispatchError, dispatcher_mod.DispatchError) as exc:
        # DispatchError: the dispatch loop failed and the worker could not be
        # stopped, so the task is parked with it on record.
        msg = str(exc)
        if json:
            print(_json.dumps({"ok": False, "error": msg}))
        else:
            console.print(literal(styled("force-dispatch failed:", "bold red"), " ", msg))
        raise typer.Exit(code=2) from exc

    if json:
        print(
            _json.dumps(
                {
                    "ok": True,
                    "mode": "synchronous",
                    "status": new_state.status,
                    "attempts": new_state.attempts,
                    "stop_reason": new_state.stop_reason,
                    "deferred_reason": new_state.deferred_reason
                    if new_state.status == "deferred"
                    else None,
                }
            )
        )
        return
    color = "green" if new_state.status == "completed" else "yellow"
    console.print(
        literal(
            f"task {task_id} finished with status={new_state.status}"
            f", attempts={new_state.attempts}, stop_reason={new_state.stop_reason}",
            style=color,
        )
    )
    if new_state.status == "deferred" and new_state.deferred_reason:
        console.print(
            f"deferred: {new_state.deferred_reason}",
            style=color,
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )


def _poll_until_running(queue_dir: Path, task_id: str, wait_seconds: float) -> bool:
    """Poll the state YAML for status='running'; return True when seen."""
    if wait_seconds <= 0:
        return False
    deadline = time.monotonic() + wait_seconds
    path = state_path_for(queue_dir, task_id)
    while time.monotonic() < deadline:
        if path.exists():
            try:
                status = load_state(path).status
            except (QueueIOError, QueueSchemaError):
                status = None
            if status == "running":
                return True
            # If it raced through "running" to "completed"/"failed", also accept.
            if status in ("completed", "failed", "awaiting_sidecar"):
                return True
        time.sleep(0.5)
    return False
