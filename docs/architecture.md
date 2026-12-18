# Architecture

This is a living document. Any PR that changes a cross-component contract,
adds or removes a top-level module under `src/claude_task_runner/`, or
introduces a new on-disk file MUST update this document in the same PR.

## Component map

```
+--------------------------------------------------------------------+
|                        CLI (cli/)                                  |
|   typer-based entry; dispatches to subcommands per concern         |
+--+------+----------+-----------+---------+--------+----------+-----+
   |      |          |           |         |        |          |
   v      v          v           v         v        v          v
+-----+ +------+ +--------+ +--------+ +-------+ +-------+ +--------+
|usage| |queue | |runner  | |sup-    | |cron / | |doctor | |worktree|
|     | |      | |        | |ervisor | |systemd| |       | |reclaim |
+-----+ +------+ +--------+ +--------+ +-------+ +-------+ +--------+
   |      |          |           |                             |
   v      v          v           v                             v
+---------------------+ +-------------------+         +---------------+
| YAML state          | | UsageSource       |         | git: per-task |
| (queue/store)       | | (usage/source)    |         | worktrees     |
+---------------------+ +-------------------+         +---------------+
                                 |
                                 v
                         +-------------+
                         | parser+drift|
                         |  + capture  |
                         +-------------+
                                 |
                                 v
                          claude /usage
```

## Data flow: lifecycle of one task

1. Operator adds a task: `claude-task-runner queue add` (or `/runner-add-task`).
   Task YAML lands in `<queue>/todo/<id>.yaml`.
2. Supervisor poll tick: reads usage, asks the throttle decision
   (`throttle.decision.decide`, via `supervisor.state_machine.step`) whether to dispatch.
   Eligible tasks go in `runner.orchestrator.dispatch_sort_key` order:
   priority, then tasks the pre-dispatch hook has not turned back before
   those it has (least recently turned back first), then id. A dispatch
   the hook turns back frees its slot at once, and the sleep before the
   next tick runs a refill pass to reuse it, up to
   `[dispatch].refill_passes_per_tick` (ADR-0042).
3. If dispatch is approved: `runner.dispatcher` spawns `claude --print
   --output-format=stream-json --verbose --model <model> --effort <effort> ...`.
   Captures `session_id` from the first stream-json `system/init` event.
4. `runner.stream` consumes NDJSON line-by-line, updating
   `<queue>/.claude_task_runner/state/<id>.yaml`. Supervisor state-machine
   transitions additionally surface as `EmitEvent` actions
   (`state_transition`, `drift_detected`, `usage_capture_error`, ...).
   `supervisor start` wires no `event_callback`, so each event is logged
   to the supervisor log at DEBUG level only, below the default
   `[logging].level` of INFO; no `events.ndjson` file is written today.
   See [Supervisor log and drift evidence](#supervisor-log-and-drift-evidence).
5. `runner.heartbeat` watches the last event timestamp; marks task `possibly_hung`
   after `task_caps.heartbeat_silence_alert_s` seconds of silence. The agent
   heartbeat does not count `tool_progress`, so it stands still through a
   long tool call; the silent-orphan reaper and startup adoption also count
   the monitor's `dispatcher_alive_at` and the worker's writes to its stream
   log (`supervisor.reconcile_silent.liveness_verdict`). The monitor ticks
   until the dispatch has recorded the run, after the worker's exit too
   (ADR-0037). The loader
   rejects an alert window under two monitor ticks
   (`dispatcher_alive_write_interval_s`), and a kill threshold under two
   heartbeat writes (`heartbeat_persist_interval_s`): the reaper measures
   each against a timestamp written once an interval, which a working task
   keeps under two intervals old.
6. If task hits a sidecar question: writes
   `<queue>/.claude_task_runner/sidecar/<id>/request-NNN.json`, transitions
   task to `awaiting_sidecar`. The request stays open until **every**
   question id it asked appears in the response's `answers` (ADR-0031) — a
   response file alone does not close it. Operator answers via
   `/runner-answer-sidecar`,
   which writes `response-NNN.json`. Supervisor re-dispatches via `claude --resume
   <session_id>`.
7. On 5h-window reset mid-task: in-flight task continues. Supervisor's
   `runner.session.plan_next_spawn` knows that resuming a task across a window
   boundary is fine because we use `--resume <session_id>`.
8. On task failure: `runner.retry` classifies the error
   (environmental | operator | task | unknown). Environmental → auto-retry.
   Other → surface to operator.
10. After the task's branch has been merged into the parent branch (e.g. by
    the `runner-merge-claude-branches` consolidation), `worktree.reclaim`
    removes the task's worktree and local branch (ADR-0034). It runs from
    `claude-task-runner worktree reclaim` on demand, or from the supervisor
    loop every `[worktree_reclaim].interval_s` when
    `[worktree_reclaim].periodic` is on. The runner still never *creates* a
    worktree; that stays the pre-dispatch hook's job (ADR-0013).

## State machine summary

States in `supervisor/states.py`:

- `Idle` — nothing pending or in flight at the account's last capture; polling only. It keeps the dispatch cap that reading calls for (see below).
- `Dispatching` — predicted 5h pct < `dispatch_pct.<band>.fivehr_slowdown_pct`.
- `SlowingDown` — predicted 5h pct in [slowdown, stop); the account's dispatch cap falls linearly from its `max_concurrency` towards 0.
- `Throttled5h` — 5h utilization ≥ `fivehr_stop_pct` for the active band.
- `ThrottledWeekly` — observed weekly utilization > `target_pct(elapsed_now)` on the trace curve, or, with `early_pct = 0`, the account's end-of-week window is not open yet (ADR-0041).
- `ErrorDrift` — last poll raised `UsageFormatDrift`; requires N clean polls to recover.
- `NoReading` — no clean usage reading for the account within `[usage].max_reading_age_s`, or none yet; takes no tasks until a capture succeeds. Every account starts here.

The state machine itself (`supervisor/state_machine.py`) is a thin
wrapper that translates the result of `throttle.decision.decide()`
into `(snapshot, actions)`. Both `decide()` and `step()` are pure;
all I/O happens in `supervisor/daemon.py` based on the action list.

### Per-tick decision (ADR-0022, variant-C)

`decide()` walks the inputs in a fixed order:

1. **Weekly first.** `throttle.curve.target_pct(elapsed_now, …)`
   evaluates the piecewise-linear curve anchored to
   `reading.seven_day.resets_at`. If `observed > target`,
   `ThrottledWeekly` with `target_concurrency=0` and an analytical
   wakeup (`elapsed_for_target_pct(observed)` mapped back to a
   datetime, clamped to the next 5h reset and `now + poll_interval_s`).
   With `early_pct = 0` the curve is a step (ADR-0041):
   `throttle.curve.window_open` is false before the last
   `eow_time_switch`, which is `ThrottledWeekly` whatever the reading,
   with the window's opening as the wakeup; inside it the target is a
   flat `eow_pct`.
2. **Then 5h.** `throttle.time_of_day.which_band(now_local, …)`
   picks `day` or `night` (wrap-aware hard step). Compare observed
   5h utilization to that band's `fivehr_slowdown_pct` /
   `fivehr_stop_pct`; classify into `Dispatching`, `SlowingDown`,
   or `Throttled5h`. The linear concurrency ramp shape is unchanged
   from ADR-0004.

A reading with no 5-hour window (`reading.five_hour is None`: the API
reports only the windows that apply to the account, and the `/usage` panel
draws only theirs; ADR-0038, ADR-0040) skips step 2, so the
weekly check alone decides between `ThrottledWeekly` and `Dispatching`,
and a weekly wakeup is not clamped to a 5h reset. `supervisor.json` then
holds `null` for the account's `last_5h_util_pct` and `last_5h_reset_at`,
and status output says "not reported" (ADR-0038).

### How the decision gates dispatch

Each tick captures `/usage` for one account (round-robin across
`[[accounts]]`; a single-account queue's unnamed reading belongs to its
only account). `step()` records the decision's `state` and
`target_concurrency` on the snapshot, and the daemon copies them into
that account's entry in `supervisor.json` `accounts`. The target is the
account's `max_concurrency` while `Dispatching`, the linear ramp while
`SlowingDown` (the number the `slowing dispatch: … target
concurrency=X/Y` notice announces, repeated whenever it changes), and 0
while throttled.

When nothing is pending or in flight the account goes `Idle` instead,
with no notice, but `step()` still makes the decision and records its
target and wakeup. The account stays `Idle` until its next capture, a full
round-robin cycle away on a multi-account queue, and tasks that arrive
in the meantime dispatch through it under that target: none if the
reading was throttled, the ramp target if it was slowing down.

An account takes tasks only while its last clean reading is at most
`[usage].max_reading_age_s` old (600 s by default; the loader rejects
less than two capture cycles, `len(accounts) × poll_interval_s × 2`).
Failed captures don't count, so `last_reading_at` in `supervisor.json`
moves only on a clean reading, while `last_capture_at`, which drives the
round robin, moves on every attempt. Every account starts in
`NoReading`, and after each tick's `step()` the daemon moves any
`Idle`, `Dispatching` or `SlowingDown` account whose reading has gone
stale into `NoReading` (`state_machine.expire_stale_readings`), with
one `notify[warn]` naming the account and when it was last read. Its
next clean reading reclassifies it. So on a multi-account queue each
account starts taking tasks once it has been read (within one cycle),
an account whose captures keep failing stops, and after a restart
following downtime longer than the limit no account runs on a reading
from before the downtime. A single-account queue reads its account
earlier in the same tick as its dispatch pass, so it still dispatches
on its first tick. `queue force-dispatch` bypasses this, as it bypasses
the throttle.

Per task, `runner.account_dispatch.choose_account` skips an account
whose state is not `Dispatching`, `SlowingDown` or `Idle`, or which is
paused, and caps each account at `account_cap`: its `max_concurrency`
lowered to its `target_concurrency`. Each account slows down on its own
5h reading. Before that, the orchestrator bounds how many tasks a tick
may start with `runner.account_dispatch.dispatch_headroom`: each declared
account's free slots under its own `max_concurrency`, from the same
per-tick resolution `choose_account` uses, summed. An account running more
than its cap (lowered while its tasks ran) adds 0 rather than taking the
others' slots, and tasks of an account no longer in `[[accounts]]` count
against none. When the queue TOML sets `[concurrency].max_concurrency`,
every in-flight task counts against it as well, and
`[concurrency].initial_concurrency`, when set, does the same until the
queue's first completion. Without those keys no account is held below its
own cap, and an edit to an account's `runner-account.toml` takes effect
within a tick. This bound does not depend on throttle state, but while an
explicit value below the accounts' sum binds, an account can run fewer
tasks than its target. `runner.account_dispatch.QueueCeiling` summarises
it: the supervisor logs `concurrency ceiling: ...` at INFO at
start and after each successful reload, and a WARNING naming both numbers
while an explicit value binds, once per config load and again when either
changes (ADR-0035). Force-dispatch without `--over-limit` waits for a free
slot: under an explicit `max_concurrency`, counted over every in-flight
task; without one, on any account. An unbound request then goes to the
first account, in declaration order, with a free slot under its own cap.
`claude-task-runner account list` shows
each account's `in_flight=N/cap` and the ceiling the files on disk give,
which `supervisor status` also prints. An account whose
`runner-account.toml` does not load (`config.loader.BrokenAccount`) takes
no new tasks and adds nothing to any of these numbers, with no policy
standing in for its file; the supervisor logs it once per error, records
it as `policy_error` in `supervisor.json`, and keeps every other account
dispatching (ADR-0035). That is while it runs. `supervisor start` reads
every account's file before it touches the queue and refuses to start
when one does not load, listing each, as it does for a queue TOML that
does not load: exit 78 (`config.loader.CONFIG_ERROR_EXIT_STATUS`) when the
content is wrong, which the systemd unit does not restart on, and exit 1
when every problem is a file or directory that could not be read and may
come back (`ConfigError.transient`, `BrokenAccount.transient`), which
systemd retries. The cron watchdog holds back the restart in both cases
and reads the files again the next tick (ADR-0035, amendment of
2026-10-16). A `config_dir` whose `~user` names no user fails the queue
TOML at load; later expansions go through `config.paths.expand_config_dir`
(a test fails on any other `.expanduser()` outside an allowlist), so a
user removed while the supervisor runs fails only that account. An account is paused while its
`account_paused/<name>` marker exists; the supervisor reads the markers
every tick, once after the state-machine step and again just before
dispatch, so `account pause` stops new dispatches on a running supervisor
within one tick (`supervisor.account_pause`).

The math is centralised in the `throttle/` package (`curve.py`,
`time_of_day.py`, `policy.py`, `decision.py`). All pure functions;
all 100% test coverage in `tests/unit/test_curve.py`,
`test_dispatch_time_of_day.py`, `test_policy.py`, `test_decision.py`.

## On-disk layout (per queue)

```
<queue>/
├── claude_runner.toml              # per-queue config; overrides defaults
├── todo/                           # input: task YAMLs awaiting dispatch
│   └── <id>.yaml
└── .claude_task_runner/            # all runtime state lives here
    ├── state/<id>.yaml             # TaskState (pydantic v2 schema) — the
    │                               #   single source of truth per task; stream
    │                               #   events are folded into it, not teed out
    ├── state/.corrupt/<id>.<ts>.yaml  # unparseable state YAMLs, quarantined
    │                                  #   (ADR-0028)
    ├── sidecar/<id>/request-NNN.json
    ├── sidecar/<id>/response-NNN.json
    ├── account_paused/<name>       # `account pause` markers (empty files);
    │                               #   `account resume` removes one. The
    │                               #   supervisor re-reads them every tick and
    │                               #   writes them only on a queue's first
    │                               #   start (`.adopted` records that)
    ├── force_dispatch/<id>.req     # `queue force-dispatch` requests, consumed
    │                               #   on the next supervisor tick
    ├── leases/<id>.json            # the lease of a task an agent runs
    │                               #   (ADR-0048): agent, token, phase,
    │                               #   restarts; written under the task's
    │                               #   state lock, reloaded at startup
    ├── logs/<id>/                  # per-attempt worker output (ADR-0025):
    │   ├── attempt-<N>.stream.jsonl  #   parsed stdout NDJSON stream (re-read
    │   │                             #   on adoption to rebuild StreamSummary,
    │   │                             #   and at startup for a worker that
    │   │                             #   exited while no supervisor ran)
    │   └── attempt-<N>.stderr        #   paired stderr (error tail kept in state)
    ├── supervisor.json             # supervisor state machine snapshot; holds
    │                               #   last_drift_message while in ErrorDrift.
    │                               #   Written only by the supervisor, from
    │                               #   memory, every tick
    ├── supervisor.pid              # PID of the running supervisor
    ├── supervisor.log              # supervisor stdout/stderr, only when the
    │                               #   cron watchdog started it (see below)
    └── usage_captures/<ts>.cap     # raw PTY captures of the supervisor's
                                    #   /usage polls (rotated)
```

Global (cross-queue):

```
~/.claude_task_runner/
├── global.lock                     # fcntl lock; single supervisor across queues
├── queues.json                     # the one queue the cron watchdog
│                                   #   manages (replaced by cron `install`
│                                   #   and `watchdog register`, removed by
│                                   #   `watchdog unregister`), and the
│                                   #   config their `--config` recorded
├── watchdog_state.json             # cron watchdog restart history + backoff
│                                   #   for the queue it manages
├── watchdog.log                    # cron watchdog output (watchdog.sh)
├── usage_captures/<ts>.cap         # raw PTY captures from the `usage` CLI
│                                   #   commands (rotated)
└── crontab.backup.<ts>             # crontab snapshot before install
```

### Supervisor log and drift evidence

The supervisor logs to stderr, so where its log lands depends on what
started it:

| Started by | Supervisor log |
|---|---|
| systemd user unit (what `claude-task-runner install` sets up by default when `systemctl --user` works) | journald: `journalctl --user -u claude-task-runner` |
| cron watchdog (`watchdog.sh` → `claude-task-runner watchdog tick`) | `<queue>/.claude_task_runner/supervisor.log` |
| `claude-task-runner supervisor start` run by hand | that terminal |

At the default `[logging].level` of INFO, `Notify` actions appear as
`notify[<level>]: <message>` lines on entry to `ErrorDrift`, `SlowingDown`,
`Throttled5h` and `ThrottledWeekly`, and when a reading goes stale and an
account enters `NoReading`. A tick that could dispatch (an account open, a
slot free) but finds no eligible task logs `no eligible tasks: N unfinished
held (...)`, counting the unfinished tasks by what holds them; it repeats
only when a count other than `in_flight` changes, and `eligible tasks
available again: N` ends the spell (see the runbook's "Nothing dispatches, but an account has room").
`EmitEvent` actions (`state_transition`,
`drift_detected`, `drift_clean_poll`, `usage_capture_error`, ...) are logged
at DEBUG level only; set `[logging].level = "DEBUG"` in `claude_runner.toml`
to see them. A usage capture that times out or cannot spawn `claude` produces
only a `usage_capture_error` event, so at INFO it leaves no trace in the log
until the account's reading is older than `[usage].max_reading_age_s`.

There is no separate drift log. Parser drift leaves three pieces of evidence:

- `claude-task-runner supervisor status` shows state `error_drift` and a
  `Last drift:` line, read from `last_drift_message` in `supervisor.json`.
- The supervisor log has one `notify[error]: parser drift: ...` line from the
  tick that entered `ErrorDrift`.
- With the TTY usage source, the capture that failed to parse is the newest
  `<queue>/.claude_task_runner/usage_captures/<ts>.cap`. A TTY capture that
  fails after `claude` started (a timeout, no claude.ai login) leaves its
  `.cap` there too. The API source writes no `.cap`, and neither does a
  capture that cannot spawn `claude`.

## Key invariants

These properties are never violated; tests and assertions enforce them.

1. **At most one supervisor process per host** — enforced by `fcntl.flock` on
   `~/.claude_task_runner/global.lock`. So the cron watchdog manages one
   queue, as the systemd unit runs one: a cron `install` or
   `watchdog register` replaces the registered queue. While another process
   holds the lock, a watchdog tick starts no supervisor and counts no
   restart (verdict `locked`).
2. **In-flight tasks are never killed by supervisor death** — supervisor
   shutdown writes state and exits; tasks continue. Supervisor restart reattaches
   to live PIDs, and records a worker that exited in the meantime from its log.
   A worker that is still running is never set to a dispatchable status: one
   the restart cannot adopt is parked `possibly_hung` (ADR-0025, amended
   2026-10-16), and `runner.dispatcher.probe_worker` decides whether a
   recorded pid is still its worker.
   Before a stopping supervisor releases its lock, it waits, briefly, for any
   dispatch thread that has started a worker to record its pid
   (`runner.spawn_gate`), so a restart can find every worker. Once SIGTERM or
   SIGINT has arrived it starts no new dispatch: not from the tick's selection,
   a forced request, a refill or a lease, and a dispatch thread already past
   selection is refused at the gate before it writes anything. A worker that
   exits while the restart is under way, after the exited-worker pass found it
   running and before adoption looked, has its run recorded from its log by
   `reconcile_orphans`, not demoted.
3. *(Retired 2026-09-25.)* This slot said a utilization decrease without a
   detected reset is `UsageFormatDrift`. Nothing ever enforced that: the check
   was written but never called, and it has been removed. Each reading is used
   as reported. The slot keeps its number because code comments cite these
   invariants by number.
4. **No new dispatch when 5h utilization ≥ the active band's stop threshold**
   (`fivehr_stop_pct` in `[dispatch_pct.day]` or `[dispatch_pct.night]`) —
   this is the safety net.
5. **Every behavior-affecting cutoff is a setting** — no magic numbers for
   thresholds/timeouts/caps in runtime code (cosmetic presentation constants
   such as log-truncation widths are exempt; see ADR-0014). The merged
   `claude_runner.toml` (per-queue overrides + package
   `config/defaults/settings.toml` + schema defaults) is the single source of
   truth; `claude-task-runner doctor` loads it through the schema and surfaces
   any invalid override.
6. **All on-disk data has a `schema_version` field** — schema evolution can be
   detected and migrations versioned.
7. **`UsageFormatDrift` halts dispatch** — supervisor enters `ErrorDrift`;
   requires `usage.drift_recovery_clean_polls` consecutive clean readings to recover.
8. **Atomic writes for state files** — every YAML/JSON state write is via
   tempfile + `os.replace` to prevent torn reads.
9. **A task worktree is removed only when nothing in it can be lost** — the
   task is `completed` and not in flight, its branch is an ancestor of
   `<remote>/<parent_branch>` right after a fetch, and `git status` is clean
   apart from allow-listed untracked paths. The branch goes with
   `git branch -d`, never `-D`. See ADR-0034.

## Extension points

Operators extend behavior without code changes:

- **Retry limit**: `[failure_classifier].failure_circuit_breaker_threshold`
  caps how many runs in a row a task may fail before it stops being retried.
- **Effort levels**: edit `[effort_levels]` in `claude_runner.toml`.
- **Pre/post-dispatch hooks**: set `[hooks].pre_dispatch_command` and
  `post_dispatch_command`. The pre-dispatch hook's exit code says what to do
  with the task (`runner.hooks.classify_pre_dispatch`): 0 dispatch; 1 wait,
  retried after a cooldown that doubles per exit 1 in a row; 66 hold until a
  file named on stdout as `BLOCKED_ON: <absolute path>` appears, changes or
  disappears; 79 hold for the operator's review (`NOT_NEEDED: <reason>` on
  stdout) until `queue release`; anything else, or a 66 or 79 without its
  lines, a hard failure (ADR-0026, ADR-0042; the runbook's "The
  pre-dispatch hook's exit codes").
- **Agent backends** (ADR-0045): the agent CLI an account drives is a backend,
  chosen per account with `backend` in `[[accounts]]` (absent means `claude`).
  Everything that depends on the CLI sits behind one interface in
  `claude_task_runner.backends`: its argv and environment, its stream format, where
  it keeps a session, how its quota is read, which models and efforts it serves,
  and which capabilities (`skills`, `git_guard`) it can promise a task. A task
  names what it needs in `needs_capabilities` (the default is both), and a backend
  that cannot give one is refused the task. A backend is found through the
  `claude_task_runner.backends` entry-point group, so a new service is a separate
  package; one other than `claude` must be switched on with `enabled = true` in its
  `[backends.<name>]` table. `account list` shows each account's backend, and the
  doctor's `backends` check says when the installed entry-point metadata is out of
  date. The built-in backends are `claude` and `agy` (the Google Antigravity CLI,
  which serves Gemini and Claude models). An `agy` login has two quota pools, so its
  `[[accounts]]` block is expanded when the settings load into one account per pool,
  `<name>.<pool>`, each with its own throttle, caps and pause. A task's model decides
  which pool it draws on, and `[dispatch].backend_order` says which backend is tried
  first when more than one can serve a task. `agy` runs a worker under a hook root
  the runner builds per account: a deny-by-default `PreToolUse` guard that hands each
  shell command to the operator's `git-guard.sh`, and a copy of the skills (see the
  runbook's "Adding an `agy` account").
- **Model tiers and data rules**: a task may ask for a tier, `[model_tiers.<name>]`,
  whose rows each name a backend, a model and an optional effort map; routing takes the
  earliest row an account can serve within a `backend_order` group (ADR-0046). A data
  rule, `[data_rules.<name>]`, lists the providers that may see a task's prompt; with
  none set (`[queue].default_data_rule`) a task may go to `anthropic` only (ADR-0047).
- **Worktree reclamation**: `[worktree_reclaim]` sets the branch template,
  parent branch, disposable untracked paths, the hook's lock file, and the
  opt-in periodic supervisor pass (ADR-0034).

## Anti-patterns (do NOT do these)

- **Don't sum local JSONL token counts as ground truth for windows.** The
  windows are server-side aggregations; local sums diverge unpredictably. See
  ADR-0001 / ADR-0008.
- **Don't hard-code thresholds.** All cutoffs are TOML settings. See ADR-0014.
- **Don't kill in-flight tasks on supervisor SIGTERM.** They are independent
  processes; reattach on restart. See ADR-0002.
- **Don't bypass the drift detection** — silent format drift is the worst
  failure mode. If drift is detected, halt dispatch until human review.
- **Don't introduce new on-disk files without updating this doc and the
  schema versioning.**
