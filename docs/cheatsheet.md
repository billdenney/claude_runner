# Cheat sheet

Quick reference for common operator tasks. Pairs with the longer
[runbook](runbook.md) and the [architecture overview](architecture.md);
links to the decision log under [decisions/](decisions/) explain the
"why" behind each knob.

## Current state at a glance

| Want to see | Command |
|---|---|
| Supervisor state + utilization | `claude-task-runner supervisor status` |
| Live 5h / weekly utilization | `claude-task-runner usage` (parses `claude /usage`) |
| Full machine-readable snapshot (state, util, next wakeup) | `claude-task-runner supervisor status --json` |
| Pending sidecar questions | `/runner-answer-sidecar` skill or `claude-task-runner sidecar list` (counts per question, not per file — see `n_outstanding_questions`) |
| Supervisor log (throttle / drift notices) | `journalctl --user -f -u claude-task-runner` under the systemd unit, or `tail -F <queue>/.claude_task_runner/supervisor.log` when the cron watchdog started the supervisor (see [where the log goes](architecture.md#supervisor-log-and-drift-evidence)) |
| Parser drift | `claude-task-runner supervisor status` shows state `error_drift` and a `Last drift:` line; with the TTY usage source the capture that failed to parse is the newest `<queue>/.claude_task_runner/usage_captures/<ts>.cap` |
| Usage capture failures (timeout / spawn) | Not logged at the default INFO level; set `[logging].level = "DEBUG"` to log `usage_capture_error` events, or reproduce with `claude-task-runner usage healthcheck` (exit 2 = timeout, or a usage error such as a queue of several accounts without `--account`; 3 = spawn error, or `claude` has no claude.ai login for that config dir, which the message says, see the runbook) |

## Configuration precedence

For every setting in `[dispatch_pct.*]` (and elsewhere):

1. **Per-queue** `<queue>/claude_runner.toml` wins.
2. **Package defaults** at `src/claude_task_runner/config/defaults/settings.toml`
   are merged underneath (deep merge — nested tables compose, scalars are
   overwritten).
3. **Schema defaults** in `src/claude_task_runner/config/schema.py` apply
   when a field is absent from both above.

So an existing per-queue TOML keeps working when new fields land — the
schema's default fills in.

## Tuning dispatch_pct

ADR-0022 (variant-C trace-following) collapsed the previous three-layer
throttle stack into two pictures the operator can hold in mind:

1. **5h side** — a day/night step function. Below `fivehr_slowdown_pct`
   dispatch is full; between slowdown and stop a linear concurrency ramp
   tapers to zero; at or above `fivehr_stop_pct` dispatch halts. Day vs.
   night is a hard step at the configured boundary. The night window
   may wrap midnight (`time_start > time_end`, e.g. 21:00→06:00) or be
   same-day (`time_start < time_end`, e.g. 01:00→10:00).
2. **Weekly side** — a single sloped target line. From 0 at week start
   rising to `early_pct` at the EOW elbow (`eow_time_switch` before
   week reset), then steeper to `eow_pct` at reset. If observed weekly
   utilization is above the target line, dispatch is THROTTLED_WEEKLY
   until the line catches up. No weekly slowdown band — all graceful
   degradation lives on the 5h side. `early_pct = 0` is a step instead
   (ADR-0041): no dispatch at all before the last `eow_time_switch`,
   then up to `eow_pct` until the reset.

### 5h side — day / night bands

| Setting | Default | When to bump | When to lower |
|---|---|---|---|
| `[dispatch_pct.day].fivehr_slowdown_pct` | 40 | Push later for queues with bursty short tasks that recover fast | Tighten for shared accounts with heavy interactive use |
| `[dispatch_pct.day].fivehr_stop_pct` | 60 | Toward 70 if you want a wider slowdown ramp | Toward 50 to halt earlier (more conservative) |
| `[dispatch_pct.night].fivehr_slowdown_pct` | 70 | Toward 80 to push harder at night | Toward 60 if night usage competes with backup jobs |
| `[dispatch_pct.night].fivehr_stop_pct` | 90 | Hardly ever — 90% leaves a 10pp safety margin | Toward 80 for extra headroom against an end-of-window burst |
| `[dispatch_pct.night].time_start` | `"21:00"` | Later if your interactive day extends later | Earlier to begin the nighttime burn sooner |
| `[dispatch_pct.night].time_end` | `"06:00"` | Later if you're a late riser | Earlier if you start work early |
| `[dispatch_pct.timezone]` | `""` (system local) | Set explicitly when running in a container with `TZ` unset, or when shared across accounts in different zones | n/a |

### Weekly side — trace target curve

| Setting | Default | When to bump | When to lower |
|---|---|---|---|
| `[dispatch_pct.week].early_pct` | 60 | Toward 70 if you want less reserved for the EOW burst | Toward 50 for a bigger end-of-week push; `0` to use the account only in the last `eow_time_switch` before its reset, up to `eow_pct` (ADR-0041) |
| `[dispatch_pct.week].eow_pct` | 95 | Toward 99 if your queue can reliably burn the final tokens; risky | Toward 90 for more safety margin |
| `[dispatch_pct.week].eow_time_switch` | `"40h"` | Lengthen if your nighttime windows are narrow and you want multiple opportunities | Shorten to confine the steep ramp closer to reset |

### How the decision composes (per tick)

1. **Weekly first.** Compute `target_pct(elapsed_now)` on the
   piecewise-linear curve. If `observed_weekly > target` →
   `THROTTLED_WEEKLY`, target_concurrency=0, wakeup analytically
   computed (when the curve rises to meet observed), clamped to the
   next 5h reset.
2. **Then 5h.** Pick day or night band by local time-of-day.
   Compare observed 5h utilization to the band's thresholds and
   classify as `DISPATCHING` / `SLOWING_DOWN` / `THROTTLED_5H`.
3. **Cap the account.** The decision's `target_concurrency` caps the
   account it was made for: its `max_concurrency` while
   `DISPATCHING`, 0 while throttled, and while `SLOWING_DOWN`
   `ceil(max_concurrency × (stop − observed) / (stop − slowdown))`.
   With `max_concurrency = 5` and the 40/60 day band that is 5 tasks
   at 40–43%, 4 at 44–47%, 3 at 48–51%, 2 at 52–55% and 1 at 56–59%.
   The ramp rounds up, so an account with `max_concurrency = 1` never
   slows down before it stops. Each account slows on its own 5h
   reading; `account list` shows `in_flight=N/cap`. An account captured
   while nothing was pending or in flight goes `IDLE` but keeps this
   cap until its next capture, so tasks that arrive meanwhile cannot
   run on an account whose last reading was throttled.
4. **Require a fresh reading.** An account takes tasks only while its
   last clean reading is at most `[usage].max_reading_age_s` old (600 s
   by default). Every account starts in `NO_READING`, and one whose
   captures fail for longer than the limit returns there with a
   `notify[warn]`; it takes no tasks until a capture succeeds. On a
   multi-account queue each account starts within one capture cycle
   (one poll per account). The limit must span two cycles, or the
   config does not load.
5. The state machine emits Notify + EmitEvent on transitions; the
   payload of `throttled_weekly_entry` carries `observed_pct` and
   `target_pct` so the operator can audit the trace-following math.
   `SLOWING_DOWN` notifies `target concurrency=X/Y` on entry and again
   whenever `X` changes.

## Common operator tasks

### Read the current supervisor state

```sh
claude-task-runner supervisor status --json
```

The JSON snapshot includes `state`, `last_5h_util_pct`,
`last_weekly_util_pct`, `target_concurrency` and `scheduled_wakeup_at` —
the inputs and output of the most recent dispatch decision, `IDLE`
included — and `last_reading_at`, when that decision's clean reading
was taken. `last_5h_util_pct` is `null` when that reading reported no
5-hour window, as the API does for an account with none (ADR-0038).

On each transition the supervisor also emits `state_transition` /
`throttled_5h_entry` / `throttled_weekly_entry` events whose payloads
carry the band, thresholds, and `target_pct`. These events are logged at
DEBUG level only, so they reach the supervisor log (journald under the
systemd unit, `<queue>/.claude_task_runner/supervisor.log` under the cron
watchdog) only when `claude_runner.toml` sets `[logging].level = "DEBUG"`.
At the default INFO level the log has just a `notify[...]` line on entry to
`SlowingDown`, `Throttled5h`, `ThrottledWeekly` or `ErrorDrift`, and when a
stale reading puts an account in `NoReading`. There is no separate
`events.ndjson` sink unless a host wires an event callback.

### See what each account and task is waiting for

```sh
claude-task-runner account list --json
claude-task-runner queue holds --json
```

`account list` gives each account's `dispatch_cap` (what dispatch allows
it now: 0 while paused, throttled, without a reading, or with a broken
settings file). That is the dispatcher's view only: `queue force-dispatch`
bypasses throttling and pauses, so it can still start a task on a paused
or throttled account, though not on one whose settings file is broken.
It also gives `weekly_catch_up_at` for a `THROTTLED_WEEKLY` account (when
the weekly curve meets its last reading, so when it should take tasks
again; `scheduled_wakeup_at` is only the next re-check) and `usage_error`
for an `ERROR_DRIFT` account (`auth`: log it in again; `format`: the usage
page changed). `queue holds` runs the supervisor's task selection once,
read-only: which tasks can start as soon as a slot is free and what holds
each of the rest. `/runner-status` words both for a non-specialist.

### Release a task the pre-dispatch hook put on hold

```sh
claude-task-runner queue holds --json        # input_holds (with files), review_holds (with reasons)
claude-task-runner queue release <task_id>   # back to pending; the hook runs again at its next dispatch
```

A hook that exits 66 (`BLOCKED_ON: <absolute path>` lines on stdout) puts
the task on an input hold, released by itself when a named file appears,
changes or disappears; one that exits 79 (`NOT_NEEDED: <reason>`) puts it on
a review hold, released only by `queue release` (ADR-0042). Exit 1 waits
`[failure_classifier].deferral_recheck_cooldown_s`, doubling per exit 1 in a
row up to `deferral_recheck_max_cooldown_s`. `queue list --order-by-dispatch`
shows turned-back tasks after the rest of their priority.

### Make a queue push harder during the day

```toml
# <queue>/claude_runner.toml
[dispatch_pct.day]
fivehr_slowdown_pct = 60
fivehr_stop_pct     = 80
```

### Stretch the EOW push window

```toml
[dispatch_pct.week]
eow_time_switch = "48h"   # was "40h" — extra night of opportunity
```

<a id="migration-from-throttle"></a>
### Migration from [throttle.*] (ADR-0022)

Old → new mapping for the `[throttle.*]` blocks that ADR-0022 retired.
The loader hard-errors on any lingering `[throttle.*]` key — the
mapping table below is the migration recipe.

| Old (`[throttle.*]`) | New (`[dispatch_pct.*]`) |
|---|---|
| `[throttle.five_hour].daytime_band_full_dispatch_max_pct` | `[dispatch_pct.day].fivehr_slowdown_pct` |
| `[throttle.five_hour].daytime_band_slowdown_max_pct` | `[dispatch_pct.day].fivehr_stop_pct` |
| `[throttle.five_hour].nighttime_band_full_dispatch_max_pct` | `[dispatch_pct.night].fivehr_slowdown_pct` |
| `[throttle.five_hour].nighttime_band_slowdown_max_pct` | `[dispatch_pct.night].fivehr_stop_pct` |
| `[throttle.time_of_day].day_end = "21:00"` | `[dispatch_pct.night].time_start = "21:00"` |
| (no equivalent) | `[dispatch_pct.night].time_end = "06:00"` (set explicitly) |
| `[throttle.weekly].pre_eow_target_pct` | `[dispatch_pct.week].early_pct` |
| `[throttle.weekly].eow_target_pct` | `[dispatch_pct.week].eow_pct` |
| `[throttle.weekly].eow_window_s = 144000` | `[dispatch_pct.week].eow_time_switch = "40h"` |
| `[throttle.five_hour].band_*` static safety floor | DROPPED — weekly trace and 5h day/night cover the same role |
| `[throttle.weekly].band_*` / `pause_at_pct` | DROPPED — `eow_pct` is the implicit cap |
| `[throttle.weekly].pacing_curve_enabled` | DROPPED — curve is always on |
| `[throttle.weekly].pre_eow_target_pct` / `pacing_slack_pp` | DROPPED slack; renamed to `early_pct` (always-on, no slack) |
| `[throttle.weekly].eow_push_nighttime_only` | DROPPED — night dispatch_pct biases nighttime via its own thresholds |
| `[throttle.time_of_day].ramp_minutes` | DROPPED — hard step at the boundary |

Run `claude-task-runner doctor` to list any TOML still carrying a
legacy block.

### Reclaim finished tasks' worktrees

```sh
# Dry run: list every task worktree as would / keep (with the reason) / FAIL
claude-task-runner worktree reclaim --queue <queue>

# Remove the completed, merged, clean ones (and their local branches, git branch -d)
claude-task-runner worktree reclaim --queue <queue> --apply
```

A worktree goes only when its task is `completed`, its branch is an ancestor
of `origin/main` after a fetch, and `git status` is clean apart from
`[worktree_reclaim].discardable_untracked`. An `agy` workspace clone
at the path `[backends.agy].workspace_template` gives its task goes, removed as
its owner (an `agy` account's `linux_user`), when its task is `completed`, it is
clean, it has no stash and every ref in it is pushed. Set
`[worktree_reclaim].periodic = true` to have the supervisor do this every
`interval_s`, and set `[worktree_reclaim].lock_file` to your pre-dispatch
hook's flock. See ADR-0034 and the runbook.

### Change the queue the cron watchdog manages

```sh
claude-task-runner watchdog queues                       # one path per line; the last is the managed queue
claude-task-runner watchdog register --queue <queue>     # manage this queue instead (the directory must exist)
claude-task-runner watchdog register --queue <queue> --config <toml>   # ...and record the TOML ticks use for it
claude-task-runner watchdog unregister --queue <queue>   # drop a queue (the directory need not exist)
```

One supervisor runs per user, so the cron watchdog manages one queue.
`register` replaces it, as a cron `install` does. A tick takes the queue's
`[watchdog]` settings from the config `--config` recorded, else from
`<queue>/claude_runner.toml`, and starts the supervisor with the same file;
registering again without `--config` drops the recorded one. When the old queue's
supervisor still holds the per-user lock, `register` says so: until that one
exits, every tick logs `verdict=locked` and starts nothing. Hand over with
`claude-task-runner supervisor drain --queue <old-queue>`. A `queues.json`
that an older version let grow lists more queues; the watchdog manages the
last, and `watchdog queues` warns about the others on stderr. See the runbook's
[Cron watchdog logs `verdict=locked`](runbook.md#cron-watchdog-logs-verdictlocked).

A tick skips a managed queue that is not an existing directory and logs an
`ERROR` line to `~/.claude_task_runner/watchdog.log` each minute. It keeps the
entry, so a queue on a filesystem that was not mounted is managed again once it
is. `claude-task-runner install uninstall` removes the crontab block but leaves
`~/.claude_task_runner/queues.json`. No tick reads it then, and a later cron
`install` replaces it with its own queue. It prints the queues still listed,
each with the `unregister` command that drops it. See the runbook's
[A registered queue was deleted or moved](runbook.md#a-registered-queue-was-deleted-or-moved).

### Stale branch cleanup

```sh
# List merged-and-deletable local branches
git branch --merged main

# Delete a merged local branch
git branch -d <branch>

# Force-delete (uncommitted work will be lost — confirm first)
git branch -D <branch>

# Delete a remote branch (uses git auth, not gh API key — works even with read-only gh)
git push origin --delete <branch>

# Prune stale remote-tracking refs after PRs auto-delete their branches on merge
git remote prune origin
```

## Coverage gate

CI fails the test job when total line+branch coverage is below 90%
(`--cov-fail-under=90` in `.github/workflows/ci.yml`). README.md's
"Development" section shows the same flag in its copy of the CI
pipeline, and `tests/unit/test_docs_coverage_gate.py` fails when the
two disagree, so change the gate in both in one commit, along with the
figure at the top of this section.

When a change pulls coverage under the gate, list the misses, leaving
out files that are already fully covered:

```sh
pytest -m "not live" --cov --cov-report=term-missing:skip-covered
```

`usage/capture.py` drives the real `claude` TUI through pexpect, and the
suite never spawns a real `claude`: `tests/unit/test_capture_tui.py` runs
`capture()` against a stand-in child that replays recorded start-up
screens, which reaches its main paths but not every failure branch. Most
misses sit in I/O-heavy modules — chiefly the typer commands in
`cli/*_cmd.py`, `runner/dispatcher` and `doctor/checks` — so new code
there needs tests of its own to hold the total above the gate.


## Dead-code gate

`tests/unit/test_dead_code.py` fails when code under `src/` is unreachable
or unused:

- A module that no console-script entry point in `pyproject.toml` imports,
  even inside a function, fails until it is deleted or listed in
  `UNREACHABLE_ALLOWLIST`.
- A name vulture reports as unused fails until it is deleted or listed in
  `VULTURE_ALLOWLIST` with the reason it stays: a test double, a field only
  serialization reads, and so on.

Deleting dead code also means deleting its allowlist entry, because an entry
that no longer matches a finding fails the gate. Run the gate on its own with:

```sh
pytest tests/unit/test_dead_code.py
```
## Add a new plan

There is no plan setting. The throttle compares the utilization
*percentages* that `claude /usage` reports against `[dispatch_pct.*]`,
and those percentages are already relative to the account's tier, so a
new tier needs no configuration of its own. `[claude].plan` and the
`[plans.*]` token budgets were removed on 2026-09-25 because no runtime
code ever read them. A `claude_runner.toml` that still sets either one
fails to load with a message saying to delete it, and deleting it
changes nothing.

What matters is which account the supervisor dispatches through and
polls. When the new tier is a different login:

1. Log in under its own config dir:
   `CLAUDE_CONFIG_DIR=~/.claude_<tier> claude /login`.
2. Point the queue at it in `<queue>/claude_runner.toml`, either through
   the legacy single-account `[claude].config_dir` or through that
   account's `config_dir` in its `[[accounts]]` block:

   ```toml
   [claude]
   config_dir = "~/.claude_<tier>"
   ```

3. From the queue directory, run `claude-task-runner doctor`. Its
   `accounts` check confirms each configured `config_dir` exists and
   is logged in.
4. Restart the supervisor. A SIGHUP reload (`kill -HUP` the PID in
   `<queue>/.claude_task_runner/supervisor.pid`) is **not** enough here.
   It re-reads `claude_runner.toml`, so the next dispatch uses the new
   account, but the `/usage` poller is built once at `supervisor start`,
   so throttling would keep reading the old account's utilization.

   ```sh
   claude-task-runner supervisor drain   # no new dispatches; returns once in-flight tasks finish
   claude-task-runner supervisor start   # or let the cron watchdog restart it on its next tick
   ```

   `drain` waits up to the task cap, plus both hook timeouts and one
   poll interval (no limit when the cap is 0). If it exits 4, the old
   supervisor is still draining, and `start` would fail on the lock; run
   `drain` again first.

   The cron watchdog restarts only the queue that
   `claude-task-runner watchdog queues` lists, the last line if it lists
   more. A cron `install` registers its queue. If yours is not that one,
   run `claude-task-runner watchdog register --queue <queue>`.

   Under the systemd unit, use `systemctl --user restart claude-task-runner`
   instead. Its `ExecStop` keeps in-flight tasks: the new supervisor
   adopts them, or they drain first when `[supervisor].adopt_workers` is
   off. A drain on its own is not enough under systemd. The unit is
   `Restart=on-failure`, so a supervisor that exits cleanly after a
   drain stays down.

SIGHUP *is* enough to retune `[dispatch_pct.*]` for the new tier. The
policy is resolved from the reloaded settings on every tick.

## Where each setting lives in the schema

For type-checking your TOML overrides locally:

```python
from pathlib import Path

from claude_task_runner.config.schema import Settings
from claude_task_runner.config.loader import load_settings

print(load_settings(Path("path/to/queue/claude_runner.toml")))
```

A schema mismatch (typo, wrong type, value out of range, a number that is
not finite, such as `inf` or `nan`, a duration longer than ten years, or a
`[dispatch_pct].timezone` this system does not know) is caught at
`load_settings` time with a Pydantic error pointing at the offending field.

## Further reading

* [Runbook](runbook.md) — long-form operator procedures (start/stop,
  drift recovery, sidecar workflow, lifecycle of a task).
* [Architecture](architecture.md) — module layout, state machine,
  on-disk file map, invariants.
* [Decision log](decisions/) — ADRs for every cross-component decision.
  Key ones for dispatch_pct:
  * [ADR-0022](decisions/0022-dispatch-pct-trace-following.md) — current dispatch policy (variant-C trace-following).
  * [ADR-0009](decisions/0009-clock-protocol-for-testability.md) — Clock protocol contract.
  * [ADR-0014](decisions/0014-all-cutoffs-as-settings.md) — every cutoff is a TOML setting.
  * [ADR-0004](decisions/0004-three-band-throttle-70-90.md) — *historical*: original three-band model.
  * [ADR-0006](decisions/0006-weekly-pause-with-eow-push.md) — *historical*: weekly pause and EOW push.
  * [ADR-0015](decisions/0015-time-of-day-band-modulation.md) — *superseded by ADR-0022*.
  * [ADR-0016](decisions/0016-dynamic-weekly-pacing-curve.md) — *superseded by ADR-0022*.
