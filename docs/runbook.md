# Operator runbook

Quick reference for common situations. Each scenario links to the
relevant component / ADR for deeper context.

## Parser drift detected

**Symptom:** `claude-task-runner supervisor status` shows state
`error_drift` and a `Last drift:` line with the parser's message. The
supervisor log has a `notify[error]: parser drift: ...` line from the tick
that entered `ErrorDrift` (journald under the systemd unit,
`<queue>/.claude_task_runner/supervisor.log` under the cron watchdog; see
[where the log goes](architecture.md#supervisor-log-and-drift-evidence)).
`claude-task-runner usage healthcheck`, which always captures through the
TUI, exits 1. No desktop notification is sent, and there is no separate
drift log.

**Causes:** Anthropic changed the `/usage` TUI layout. Most common forms:
field rename (`Resets` → `Resets at`), new section added, ANSI escape
sequence variant. A message naming `rate-limit headers` comes from the
API source, which an account reads alone under `[usage].source = "api"`,
or under `"api_then_tty"` with a long-lived token; otherwise the API
source's failure is an INFO `falling through to TTY` log line. It means a
7d header is missing, only one of the two 5h headers came back, or a
response without the 5h pair did not show that no 5-hour window applies:
the message lists each check that failed. A response with the 7d pair, no
header naming a 5-hour window, only windows the source knows, and a
representative claim of another window (`seven_day`) is not drift: it
reads as an account with no 5-hour window (ADR-0038).

The TTY parser's message `5-hour usage block not found, and the panel does
not show that no 5-hour window applies: ...` is the same rule on the
`/usage` screen (ADR-0040). A complete panel with a `Current week (all
models)` section, no `Current session` heading anywhere, and every `NN%
used` gauge under a `Current week (...)` or credit heading reads as an
account with no 5-hour window. The message lists each check that failed:
a panel that is not complete, whose fetch failed, or that was dismissed; a
5-hour heading without its percentage and reset; or gauges under headings
that name no known window, which is how a renamed session section shows. A
forensics `.cap` holds the capture's cleanup too, whose render keeps only
the panel's lower rows, so `parse-file` on one reports `the panel was
dismissed` for a panel without a session section; the bytes `usage capture
--save` writes stop before the cleanup.

**Steps:**
1. Get the raw output. With the TTY usage source, the capture that failed
   to parse is already on disk as the newest
   `<queue>/.claude_task_runner/usage_captures/<ts>.cap`. To record a fresh
   one, run `claude-task-runner usage capture --save /tmp/drift-$(date +%s).cap`.
2. `claude-task-runner usage parse-file <path-to.cap>` to see the parse
   failure.
3. Inspect the `.cap` (cat with ANSI rendering) to identify what changed.
4. Update `usage/parser.py` state machine (or add a fixture variant).
5. Run `pytest tests/unit/test_parser.py` until green.
6. Commit fixture under `tests/fixtures/usage/<date>_<reason>.cap` so the
   regression is locked in.
7. Save the fix-validating fixture as `*.keep` to exempt from rotation.
8. Restart supervisor. After 3 consecutive clean polls, it leaves
   `ErrorDrift`.

## An account stays in `no_reading`

**Symptom:** `claude-task-runner account list` shows an account in state
`no_reading` with `in_flight=N/0`, and dispatch sends it no tasks. When a
reading went stale, the supervisor log has one
`notify[warn]: no clean usage reading for account '<name>' since <time>,
over the <limit> s limit; ...` line.

**Expected at start:** every account starts in `no_reading`, including
after the upgrade to `supervisor.json` schema 7, and leaves it at its first
clean reading, within one capture cycle (one poll per account). No notice
is sent for that.

**Causes when it persists:** that account's `/usage` capture keeps timing
out or failing to spawn. Those failures log only DEBUG `usage_capture_error`
events, and they don't count as readings, so after
`[usage].max_reading_age_s` (600 s by default) the account stops taking
tasks. Other causes: the supervisor was down for longer than the limit, or
`[[accounts]]` changed and only a SIGHUP followed. A reload doesn't rebuild
the usage source, so an account added that way is never read. With
`[usage].source = "api_then_tty"`, an account with a long-lived token
(`<config_dir>/oauth-token`, ADR-0021) is read through the API alone, the
only account of a one-account queue included: a revoked token shows as
failed readings rather than falling back to `claude /usage`.

A TTY capture waits for the `/usage` panel to finish its own fetch
(ADR-0040). `the /usage panel was not complete within <n>s: it still shows
'Refreshing…'` means the fetch did not land within
`[usage].capture_usage_timeout_s`; `the /usage panel could not refresh its
numbers: '<line>'` means the panel reported the fetch failed (the line is
its own message, such as `Could not refresh usage data`), and the next
capture tries again.

**Steps:**
1. Set `[logging].level = "DEBUG"` and look for `usage_capture_error`
   events.
2. Capture as that account by hand: `CLAUDE_CONFIG_DIR=<its config_dir>
   claude /usage`, or `claude-task-runner usage --config
   <queue>/claude_runner.toml --account <name> healthcheck` (on a
   one-account queue `--account` can be left out). Both read the
   account's own `config_dir`, as the supervisor does; `[claude].config_dir`
   counts only when the queue declares no `[[accounts]]`.
3. Fix what the capture shows (login, network, the config directory). The
   account leaves `no_reading` at its next clean capture. Meanwhile
   `claude-task-runner queue force-dispatch <task_id>` bypasses this check,
   as it bypasses the throttle.
4. After changing `[[accounts]]`, restart the supervisor.

## A usage capture says `claude` has no claude.ai login

**Symptom:** `claude-task-runner usage --account <name> healthcheck` (or
`render`, `json`, `capture`, `refresh`) fails within a few seconds, and the
message says `claude for config dir <dir> bills as 'API Usage Billing', so
/usage shows no plan limits: <dir>/.credentials.json holds no current
claude.ai login. ...` (or `'Claude API'`). `healthcheck` exits 3, as for a
spawn error. An account the supervisor reads through the TTY source enters
`error_drift` with that message as its `Last drift:` line, and the log has
one `notify[error]: usage login failed: ...` line.

**Cause:** the TTY capture reads the plan's limits through the account's
claude.ai login, which `claude` keeps in `<config_dir>/.credentials.json`.
The welcome banner names API billing instead of the plan when that login is
missing, or expired with no refresh token (`API Usage Billing`, usually with
`Not logged in · Run /login`), or when `claude` runs on a credential that
carries no subscription (`Claude API`). A `claude setup-token` token is one:
it is for inference only, so the capture never uses `<config_dir>/oauth-token`
and drops an inherited `CLAUDE_CODE_OAUTH_TOKEN` (ADR-0039). The dispatcher
and the API source still use the token, so dispatch is unaffected.

**Steps:**
1. Confirm what the CLI sees, in a shell without the token variable:
   `env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR=<dir> claude auth status
   --text`. `Login: Expired` or `Not logged in` is this case.
2. Log in to the plan's claude.ai account (Max, Team, ...) for that config
   dir: `env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR=<dir> claude auth
   login --claudeai`, or `/login` inside `claude` started the same way. For
   the default `~/.claude` leave out `CLAUDE_CONFIG_DIR`. This rewrites
   `<dir>/.credentials.json` and leaves `<dir>/oauth-token` as it is.
3. Re-run the healthcheck; it prints `PASS 5h=...% weekly=...%`. An account
   in `error_drift` leaves it after `[usage].drift_recovery_clean_polls`
   clean readings.

A later login to the same claude.ai account elsewhere can revoke this
login's refresh token (the failure behind ADR-0021); the capture then
reports this again, and step 2 repeats.

## Fewer tasks in flight than the accounts' caps allow

**Symptom:** The accounts are dispatching, not paused, and tasks are
eligible, but the queue's total in flight stops at one number below the sum
of the accounts' caps: `claude-task-runner account list` shows an account
with free slots (`in_flight=2/5`) that receives nothing.

**Cause:** `[concurrency].max_concurrency` in `claude_runner.toml` is set
below the sum of the accounts' own `max_concurrency` (their
`runner-account.toml` files), and caps the whole queue. Without that key,
the per-account caps are the only limit (ADR-0035). The supervisor log has
a line like this once per config load, and again whenever either number
changes:

```
[concurrency].max_concurrency = 5 holds the queue below its accounts' own caps, which sum to 8 (personal 5 + work 3): at most 5 tasks run at once. ...
```

Before a first task completes in the queue, a set
`[concurrency].initial_concurrency` caps it the same way.

**Steps:**
1. Find the ceiling the supervisor uses: it logs
   `concurrency ceiling: ...` at INFO at start and after each SIGHUP
   reload, e.g. `concurrency ceiling: 5 from
   [concurrency].max_concurrency, which binds: the accounts'
   max_concurrency sum to 8 (personal 5 + work 3)`. `claude-task-runner
   supervisor status` (or `account list`) prints the same line for the
   files as they are on disk now.
2. To let each account run up to its own cap, delete `max_concurrency` (and
   `initial_concurrency`, if set) from `[concurrency]` in
   `claude_runner.toml`, then send the supervisor SIGHUP (`kill -HUP` the
   PID in `<queue>/.claude_task_runner/supervisor.pid`); it applies the
   change on its next tick and logs `concurrency ceiling: 8, the sum
   of the accounts' max_concurrency (...)`.
3. To change one account's share, edit that account's
   `<config_dir>/runner-account.toml`. The supervisor re-reads it every
   tick; no SIGHUP is needed.
4. Keep `max_concurrency` only as a deliberate global cap. The warning
   repeats on each reload while it binds.

## An account that runs as another Linux user is not read through the TTY capture

**Symptom:** the settings do not load, with an error that names the account and says the TTY
usage capture runs claude as the supervisor, not as the account's user; or the doctor's
`usage_capture_accounts` check FAILs; or `claude-task-runner usage render` (or `json`,
`healthcheck`, `capture`, `whoami`, `refresh`) says the same for the account.

**Cause:** an account with a `linux_user` other than the supervisor's own runs its workers
through `sudo -n -u <user>`, but the TTY capture (`[usage].source = "tty"` or
`"api_then_tty"`) runs `claude /usage` as the supervisor. For an account with an empty
`config_dir` that reports the supervisor's own usage under the account's name; for one
with a `config_dir` it prepares and reads another user's directory as the supervisor. The
runner refuses both rather than throttle on the wrong numbers.

**Fix:** read such an account through the API source, which reads that user's own token:
`[usage].source = "api"` in the queue's `claude_runner.toml`. The account's token is the
`oauth-token` file of its `config_dir` (a `claude setup-token` token) or its
`.credentials.json`. `usage whoami --quick` still works for it; the form that captures does
not.

## The supervisor acts in another user's home as that user

**Symptom:** a task on an account with a `linux_user` is not dispatched, with `could not ask
'<user>' whether session <id> is under ...` in the supervisor's log (or `claude-task-runner queue
force-dispatch` says it), or the dispatch is refused with `cannot prepare <home>/.claude.json
as '<user>'`; the doctor's `account_sudo` check FAILs naming `sh`; the `accounts` check says
it `cannot check` the account's directory.

**Cause:** the account's sessions and its `.claude.json` are in that user's home, which the
supervisor may not be able to enter. It looks for a session with `find`, and reads and
replaces `.claude.json` (to trust the task's directory), as that user, through `sudo -n -u
<user> env HOME=<home> sh -c ...`. A `sudoers` rule that lists commands has to allow `sh`
(and `kill`, for stopping a worker) for the supervisor's user, as `/etc/sudoers.d/` in the
doctor's remediation does with `NOPASSWD: ALL`. A session that cannot be looked for is not
taken for "no session": the task keeps it and is not dispatched until the question can be
asked, since planning from its prompt would discard it.

**Fix:** make `sudo -n -u <user> sh -c 'exit 0'` work for the supervisor's user, then
`claude-task-runner doctor`.

## An account file is broken

A broken account file is fatal when the supervisor starts and non-fatal
while it runs (ADR-0035, amendment of 2026-10-16). The same holds for an
account whose `linux_user` needs `sudo` while `sudo` is not on PATH: no
worker could start for it.

**Symptom at start:** The supervisor does not start. `supervisor start`
prints every account that cannot take tasks:

```
supervisor not started: 1 account cannot take tasks:
  work: Invalid TOML in /home/bill-work/.claude/runner-account.toml: Expected '=' after a key in a key/value pair (at line 3, column 17)
Fix each one (a runner-account.toml can also be deleted for the defaults), then start the supervisor again. Once the supervisor runs, a problem like this only stops new tasks on its account.
```

It exits 78 when the content or the path is wrong, which only a fix helps:
a parse or validation error, an empty file, `[throttle.*]`, a directory
where the file belongs, a symlink loop, a name too long, a path through
something that is not a directory, a FIFO or device where the file
belongs, a `linux_user` that needs a missing `sudo`. Under
systemd, `systemctl --user status claude-task-runner` then shows the unit
`failed` with `status=78`, the message is in `journalctl --user -u
claude-task-runner`, and the unit is not restarted (its
`RestartPreventExitStatus=` lists 78). It exits 1 instead, with an extra
line saying the problem may clear up by itself, when every problem is a
file or directory that could not be read for now: the account's
`config_dir` does not exist (a mount not up yet at boot), permission is
denied, the file is a symlink to a file that does not exist yet, or a
network mount reports an I/O, stale-handle or not-connected error. systemd
retries that, up to `StartLimitBurst`, so a late mount recovers by itself.

Under the cron watchdog, `~/.claude_task_runner/watchdog.log` has, in
place of the verdict line when a restart is due, `watchdog: ERROR
queue=... N account(s) cannot take tasks, so its supervisor was not
restarted: ...`, the tick exits 1, and no restart is
counted. For the kind that may clear up, the line is a WARNING ending
`this may clear up by itself, and the next tick tries again`, and the tick
exits 0, until the problem has lasted
`[watchdog].transient_config_escalation_s` (10 minutes by default); from
then on it is an ERROR again, saying how long it has lasted. A queue TOML
that does not load is logged the same way, as `... config=... does not
load, so its supervisor was not checked or restarted ...`.
`claude-task-runner install` refuses to install while a file is broken.

A queue TOML that does not load stops the start the same way, with exit
78 (exit 1 for a file that does not exist or cannot be read for now,
including a `<queue>/claude_runner.toml` symlink whose target is not there
yet) and the queue TOML's own error (`Settings validation failed: ...`).
That includes an account's `config_dir`, or `[claude].config_dir`,
starting with `~user` for a user that does not exist, or holding a NUL
byte. Every other command that reads the queue TOML exits with the same
status and prints the error without a traceback: `account list`, `account
pause`, `account resume`, `supervisor status`, a waiting `supervisor
drain` without `--timeout`, `doctor`, `usage`, `install`, `install
uninstall`, `queue list`, `queue add`, `queue backfill-working-dir`, `queue
force-dispatch`, `worktree reclaim` and `watchdog register`. Most print
`configuration error: ...`; with `--json` it is `{"ok": false, "error":
...}`. The one exception is `watchdog tick`, which logs it as above.

**Symptom while running:** One account gets no new tasks while the others
dispatch as usual. The supervisor log has, once per error (and again after
each edit that leaves the file broken):

```
account 'work' takes no new tasks until this is fixed: Invalid TOML in /home/bill-work/.claude/runner-account.toml: Expected '=' after a key in a key/value pair (at line 3, column 17)
```

`claude-task-runner account list` prints `policy error:` with the same text
for that account (with `--json`, in that row's `policy_error`) and exits 1;
output with `"ok": false` is an error instead of a listing, since exit 1
also means the queue TOML could not be read for now. `supervisor status`
prints it as
`Account error:`; `doctor` fails `account_policies`. When no account can
take tasks, the log also says `no account can take tasks (...): nothing is
dispatched until one is fixed`. If a user named by a `~user`
`config_dir` is removed while the supervisor runs, the supervisor reports
that account the same way, but the commands that reload the queue TOML
(`account list`, `supervisor status`, `doctor`) refuse it with exit 78, as
at start.

**Cause:** The account's `<config_dir>/runner-account.toml` is there but
cannot be read, is empty (zero bytes, often a save that was cut short), is
a symlink to a file that does not exist, is not TOML, still has a
`[throttle.*]` table, or sets a value the schema rejects (a
`max_concurrency` of 0, an unknown key); or the `config_dir` itself does
not exist or cannot be searched; or the account's `linux_user` needs `sudo`
and `sudo` is not on PATH. The supervisor does not guess a policy for it
(ADR-0035): while
it runs, the account takes no new tasks, its running tasks finish as
usual, and it adds nothing to the queue's concurrency ceiling. Only a
`config_dir` that exists without the file means the defaults.

**Steps:**
1. Fix the file (or directory, or mount) the error names.
   `claude-task-runner account list` exits 0 again once every account's
   file loads.
2. If the supervisor refused to start with exit 78, start it again:
   `systemctl --user start claude-task-runner` (a unit stopped by 78 is not
   restarted on its own), or wait for the next cron watchdog tick. After
   exit 1, systemd and the watchdog keep trying (the watchdog's WARNING
   turns into an ERROR once the problem has lasted
   `[watchdog].transient_config_escalation_s`); if the unit reached its
   start limit, `systemctl --user reset-failed claude-task-runner` and
   start it.
3. If it was running, nothing else is needed: the supervisor re-reads the
   file every tick, logs that the account `takes tasks again`, saying
   what cleared, and dispatches to it on that tick: `<path> loads` for a
   fixed file, `its config_dir can be read, and <path> loads` for a
   `config_dir` that is back, and `sudo is on PATH` once `sudo` is
   found. If the account was broken for longer than
   `[usage].max_reading_age_s`, it waits for its next clean usage reading
   first, within one capture cycle.
4. Deleting the file instead gives the account the defaults
   (`max_concurrency = 1`, the queue's `[dispatch_pct.*]`); the log line
   then says the file `does not exist, so the defaults apply`, as it does
   (after `its config_dir can be read, and`) when a `config_dir` that did
   not exist appears without the file. An empty file is not the same as no
   file: it stays broken until it is deleted or filled in.

## Supervisor crashed repeatedly (watchdog crash-loop)

**Symptom:** `~/.claude_task_runner/watchdog.log` shows multiple restarts
in a short window. `<queue>/.claude_task_runner/supervisor.log` ends with the
same exception each time.

This section covers the cron watchdog. Each tick takes the managed queue's
`[watchdog]` settings from the config that `install --config` or
`claude-task-runner watchdog register --config` recorded for it, else from
`<queue>/claude_runner.toml`, else the package defaults, and starts the
supervisor with the same file. A change applies from the next tick.

Under the systemd unit, systemd
restarts the supervisor itself (`Restart=on-failure`), `RestartSec` after
each crash, and stops once it has started the unit more than
`StartLimitBurst` times within `StartLimitIntervalSec`. It does not
restart a supervisor that exited 0 (a stop or a finished drain) or 78 (it
refused to start because its configuration's content is wrong; see "An
account file is broken"). A start refused because a file could not be read
yet exits 1 and is retried. `install` writes
those three from the queue's `[watchdog].restart_cooldown_s`,
`[watchdog].crash_loop_threshold` and `[watchdog].restart_backoff_max_s`
(30 s, 5 and 600 s by default). The cron watchdog reads the cooldown only
when cron runs it, once a minute, so under cron a cooldown under a minute
acts as one minute. After changing them, re-run
`claude-task-runner install`: it rewrites the unit and reloads systemd, and
the next crash uses the new values without the supervisor being restarted.
Until then `claude-task-runner doctor` warns under `watchdog_installed`,
naming each directive of the installed unit that differs from what
`install` would write now. It also warns when the unit runs another
queue's supervisor or starts a binary that is no longer there.
Read the exception with `journalctl --user -u claude-task-runner`. Once the
cause is fixed, `systemctl --user reset-failed claude-task-runner` clears
the start limit, and `systemctl --user start claude-task-runner` starts the
supervisor again.

**Steps:**
1. Check that the watchdog is backing off. It counts the restarts since
   the supervisor last stayed up `min(10 × restart_cooldown_s,
   restart_backoff_max_s)`, 300 s by default. After
   `[watchdog].crash_loop_threshold` of them (5 by default), ticks log
   `verdict=backoff` with `backing off until <time>`. The wait from one
   restart to the next doubles, from twice the cooldown up to
   `[watchdog].restart_backoff_max_s` (600 s by default). So a supervisor
   that dies on every start is restarted about six times an hour, not every
   minute. Once it stays up 300 s, the count starts over. Nothing sends a
   notification; `watchdog.log` is the record.
2. Read `supervisor.log` for the failing exception. Common causes:
   - Disk full → `usage_captures/` rotation hadn't run; clear old captures.
   - Settings TOML invalid → `claude-task-runner doctor` (loads the TOML
     through the schema and reports the offending field).
   - A leftover `~/.claude_task_runner/global.lock` is not a cause. The OS
     releases the lock when its holder dies, and the next supervisor locks
     the same file. `claude-task-runner doctor` reports under `global_lock`
     whether a live supervisor holds it. Do not remove the file while one
     does: the next supervisor would lock a new file and run beside it.
3. Once root cause is fixed, manual restart: `claude-task-runner supervisor start`.

## Task `possibly_hung` for hours

**Symptom:** A task's state shows `possibly_hung` and last_heartbeat is
N hours old.

A supervisor may still be monitoring the worker of a task the per-tick
reaper parked as `worker_still_running` (its monitor fell silent long
enough for the reaper to judge it so). The task then stays parked until
the worker exits, and its run is recorded as usual: the monitor does not
write it back to `running`. Step 1 shows whether the worker is still
making progress.

**Steps:**
1. Read `<queue>/.claude_task_runner/logs/<id>/attempt-N.stream.jsonl` —
   does it show partial progress, or is it truly silent?
2. Check the underlying `claude` PID via `ps -ef | grep <session_id>`.
   If the process is alive but not emitting events, it may be hung on
   an API call. Kill it: `kill <pid>`.
3. The runner will mark the task `failed` (environmental); on next tick
   the supervisor will dispatch via `--resume <session_id>` automatically.
4. If hangs are common, set `task_caps.heartbeat_silence_kill_s` (default
   0, off) to e.g. 600. The dispatcher then stops a worker that writes no
   stream output for that long, checking every 10 s (ADR-0037). A long
   tool call is not silence: claude writes a `tool_progress` line every
   30 s while one runs. Whatever this is set to, a worker that writes
   nothing at all is stopped at its duration cap
   (`task_caps.max_duration_s_per_task`, 4 h by default).

## After a restart, a task is `failed` or `possibly_hung` while its worker still runs

**Symptom:** after `systemctl --user restart claude-task-runner` (or any
supervisor restart), `claude-task-runner queue states` shows a task as
`possibly_hung` with stop reason `worker_still_running` or
`silent_on_restart`, but its `claude` worker is still running and its
stream log is still growing. A runner older than 2026-10-16 showed such a
task as `failed` with stop reason `orphaned_by_supervisor_restart`, and
could dispatch it again beside the running worker.

**Cause:** workers survive a restart (`KillMode=process`) and the new
supervisor adopts each one that showed a sign of life within
`[task_caps].heartbeat_silence_alert_s` (300 s by default): an agent event,
a monitor tick from the previous supervisor, or a write to its stream log,
which claude makes every 30 s even during a long Bash call. A worker that
showed none for longer than that (one hung in an API call, say), every live
worker when `[supervisor].adopt_workers` is off, and a worker no state
records (found by its stream log) are parked as `worker_still_running`
instead: a `failed` task would be dispatched again, and two workers in one
worktree corrupt its branch. The same park happens when a dispatchable
task turns out to have a worker still running, and when a worker cannot be
stopped after its dispatch loop failed (see "A run failed with
`dispatch_loop_error`"). The supervisor reports each park (a `warning`
notification and a `live_worker_parked` event).

While a `worker_still_running` worker runs it holds a slot of the account
it runs on (`account list` counts it), and nothing dispatches its task. It
is released when it exits, or when it reaches its task's duration cap
(`[task_caps].max_duration_s_per_task`, or the task's own
`max_duration_s_override`), at which the supervisor terminates its process
group. Either way the supervisor records its run from its log within a
tick (`recorded exited worker for task <id> from its log`; a capped run is
recorded as killed by the duration cap), and the task gets that run's
status.

**Steps:**
1. Find the worker. The state's `error` names its pid
   (`claude-task-runner queue show <id>`). Check that the pid is still the
   worker: `readlink /proc/<pid>/fd/1` prints the attempt's log,
   `<queue>/.claude_task_runner/logs/<id>/attempt-N.stream.jsonl`.
2. To release a parked worker before it exits or reaches its cap (it is
   stuck, say), stop it: `kill -TERM -<pid>` (the minus signals its process
   group). The supervisor records its run within a tick and the task is
   dispatched again as its status allows. `queue force-dispatch` refuses a
   parked task, with or without `--allow-live-worker`, and says so; that
   flag applies only to a pending, failed or deferred task (or one with no
   state yet) whose worker no state records (one found writing the task's
   stream log).
3. Check for a second worker on the same task, which a runner older than
   2026-10-16 could start. Every worker's working directory is the task's
   worktree:
   `for p in $(pgrep -f 'claude --print'); do echo "$p $(readlink /proc/$p/cwd)"; done`.
   If two share the worktree, stop the newer one (its log has the higher
   attempt number) with `kill -TERM -<pid>`.
4. A `silent_on_restart` or `silent_steady_state` park is left only when
   the worker named in `error` is gone (one that still runs is parked as
   `worker_still_running`). To run the task again, set its state to
   `failed` (`status: failed` in
   `<queue>/.claude_task_runner/state/<id>.yaml`, with the supervisor
   stopped) and the supervisor resumes its session.

   A runner older than 2026-12-14 also left this park on a task whose
   worker had finished, when its dispatch took longer than
   `heartbeat_silence_alert_s` to record the run after the worker exited:
   the monitor thread stopped ticking at the exit. The journal then shows
   `reaped silent orphan task <id>: verdict=silent ... sigtermed=False`
   followed by `task <id>: status changed to possibly_hung; standing down so
   the concurrent writer's record wins`, and the stream log ends with a
   `result` event. The run was not recorded. Read the result and the task's
   branch: if the work is done and pushed, set `status: completed`, and
   otherwise `failed`, as above.

   A current runner needs no such edit. The monitor ticks until the run is
   recorded, so the reaper does not park a task whose dispatch is still
   recording it; and if the record comes after a silent park of its own
   attempt, it replaces the park (`task <id>: recording attempt N over its
   silent_steady_state park (<status>)`). Only a park whose dispatch never
   records the run stays. If the run is still not recorded 30 minutes after
   the worker's exit, the supervisor logs `task <id>: its worker exited at
   ... and its run is still not recorded after 1800s` and the reaper parks
   the task. That dispatch is stuck: if the park is still there once the
   supervisor has been restarted, repair the task as above. Look at the
   host's load and swap (`sar -q`, `sar -S`), which caused the slow records
   seen so far.

## A task's state file was quarantined at startup

**Symptom:** the supervisor's log says
`quarantined N corrupt state file(s) on startup: [...]`, with a `warning`
notification (`corrupt-state quarantine: task <id> ...`) and a
`corrupt_state_quarantined` event per task. The task's state file is now
`<queue>/.claude_task_runner/state/.corrupt/<id>.<timestamp>.yaml`.

**Cause:** at startup, before any other recovery pass, the supervisor moves
every state file it cannot load into `state/.corrupt/` (ADR-0028), so that
no pass skips the task forever. A file fails to load when a crash or power
loss truncated it, when a hand edit broke it, or when it records a value no
process or date can hold: a `pid` (the task's or a run's) below 1 or above
2147483647, the C `pid_t` maximum, or an integer of more than 4300 digits.
The runner never writes such a value; only a hand edit or bit rot does. The
quarantine then decides the task from what it can still read at the head of
the file:

- A `completed` task gets a minimal state that keeps `completed`, so its
  finished work is not redone. Its runs and session id are not kept.
- A task whose worker still runs (the recorded worker, or a process writing
  the task's stream log) is parked `possibly_hung` with that worker on
  record (see the section above), so no second worker starts.
- Any other task has no state, reverts to pending and runs again from the
  start, even if its last worker had finished: the quarantined file's
  record of that run is not read.

**Steps:**
1. The quarantined copy keeps the original bytes:
   `ls <queue>/.claude_task_runner/state/.corrupt/`. Compare it with the
   task's log, `<queue>/.claude_task_runner/logs/<id>/`, to see what the
   last attempt did.
2. To keep a task from running again (its work is done, say), stop the
   supervisor, then look for `<queue>/.claude_task_runner/state/<id>.yaml`.
   A task left without state can be dispatched on the supervisor's first
   tick, so a file there is a new attempt's record. Do not move the copy
   over it: with `[supervisor].adopt_workers` on (the default) that
   attempt's worker keeps running after the supervisor stops, and its
   record would be lost. Start the supervisor again and let the attempt
   finish.
3. With no such file, fix the copy, set its `status: completed`, move it
   back to `<queue>/.claude_task_runner/state/<id>.yaml`, and start the
   supervisor. A `pending` or `failed` copy is dispatched again. A
   `running` one is settled at startup like any task whose worker is gone,
   which runs it again unless its log ends in a successful result. A copy
   moved back unfixed is quarantined again.

## A run failed with `dispatch_loop_error`

**Symptom:** a run in `claude-task-runner queue show <id>` has stop reason
`dispatch_loop_error` and the error `dispatch loop raised <Exception>:
<message>`. The supervisor log has an ERROR with a traceback, `task <id>:
dispatch loop raised ...; stopping worker pid=<pid>`.

**Cause:** the supervisor's loop that watches a worker raised: a bug in the
runner, a clock step, a cap kill that could not confirm the worker died, or
a monitor thread that could not start. Rather than leave the worker running
unwatched, the supervisor stopped it and recorded the run as failed. The
failure counts toward the circuit breaker, and the task is dispatched
again. A worker that had already written its terminal result, or had
exited on its own, keeps its own record instead, and one whose cap kill
raised is recorded as killed by that cap.

A worker the supervisor cannot stop may still be running, so no run is
recorded: the task is parked `possibly_hung` with stop reason
`worker_still_running`, as in the section above. The log says why the stop
failed: `could not stop worker pid=<pid> after its dispatch loop failed`
when the kill itself failed, or, for an adopted worker that outlived its
SIGKILL, `subprocess leak: adopted worker pid=<pid> did not exit ...`.
`queue force-dispatch` with no supervisor running prints `force-dispatch
failed: ... could not be stopped and is parked` and exits 2.

**Steps:**
1. Read the traceback in the supervisor log, and report it: the loop is not
   meant to raise.
2. If several tasks fail this way in a row, stop the supervisor
   (`systemctl --user stop claude-task-runner`) until the cause is fixed.
   Each failure counts toward its task's circuit breaker, and a fault in
   the loop fails every task it watches. Afterwards, set a task the breaker
   stopped back to `status: pending` in
   `<queue>/.claude_task_runner/state/<id>.yaml`, with the supervisor
   stopped: no `queue` command resets a circuit breaker.
3. For a parked worker, follow steps 1 and 2 of "After a restart, a task is
   `failed` or `possibly_hung` while its worker still runs". A pipe-backed
   worker (`[supervisor].adopt_workers` off, or `queue force-dispatch` with
   no supervisor running) has a pipe as its stdout, not its log, so
   `readlink /proc/<pid>/fd/1` prints `pipe:[...]`; `ps -o args= -p <pid>`
   shows whether the pid is still a `claude` worker.

## Weekly throttled, no dispatch resuming

**Symptom:** Supervisor in `ThrottledWeekly`, observed weekly
utilization above the trace target for the current elapsed fraction.

**Steps (ADR-0022 — variant-C trace-following):**
1. Compute the current curve target: at elapsed fraction `t`, the
   target is `(t / (1 - eow_frac)) * early_pct` (pre-EOW) or
   `early_pct + ((t - (1 - eow_frac)) / eow_frac) * (eow_pct - early_pct)`
   (EOW segment). With defaults `early_pct=60`, `eow_pct=95`,
   `eow_time_switch="40h"`, the EOW elbow is at `t ≈ 0.76`.
   With `early_pct = 0` the account waits for its end-of-week window
   instead (ADR-0041): the supervisor message names the time it opens,
   `eow_time_switch` before the reset, and from then on the target is a
   flat `eow_pct`.
2. The supervisor's `scheduled_wakeup_at` should already point to
   the analytical catch-up time (when the curve rises to meet
   observed); confirm via `claude-task-runner supervisor status`.
3. If catch-up is far in the future and you have urgent work, either
   raise `[dispatch_pct.week].early_pct` for the queue, or use
   `claude-task-runner queue force-dispatch <task_id>` to bypass
   the throttle for that one task.

## Sidecars piling up

**Symptom:** `claude-task-runner sidecar list` shows many open requests.
(`queue states --status awaiting_sidecar` is not the count: a task keeps
that status after its questions are answered, until it runs again.
`claude-task-runner queue holds` counts the answered ones as able to start.)

**Steps:**
1. From Claude Code, `/runner-answer-sidecar` lists all open sidecars.
2. Walk through them; each click resolves one (no typing needed for the
   common case).

## Adding an `agy` account (Google Antigravity CLI)

`agy` serves Gemini models and Claude models through one login, and its prompts and
the files its tools read **go to Google**. It is off until you switch it on, a task
needs the operator's git guard before it will run there (ADR-0045), and **an `agy`
account runs as a Linux user of its own**: the guard is a hook the worker's own user
runs, and it only holds against a worker that tries to get past it when that user
cannot write what the hook runs or read what you keep in your home. The runner
refuses an `[[accounts]]` block for `agy` that has no `linux_user`, and it creates no
user: the steps below are yours.

**Steps** (the user is called `agy-worker` here; `me` is the user that runs the
supervisor):

1. **Create the user** with no password and a home only it can enter:
   `sudo adduser --disabled-password --gecos "" agy-worker`, then
   `sudo chmod 750 /home/agy-worker`. Check that it cannot read your home (`sudo -u
   agy-worker ls /home/me` must fail) and that your own credentials are mode 600.
2. **Let the supervisor act as it**, passwordless and only as it: a line in
   `/etc/sudoers.d/agy-worker` such as `me ALL=(agy-worker) NOPASSWD: ALL`. The
   doctor's `account_sudo` check runs `sudo -n -u agy-worker /bin/true`.
3. **Install `agy` where that user can run it** (for example `/usr/local/bin/agy`) and
   sign it in as that user, with its own home: `sudo -u agy-worker -H agy login`.
   Use that absolute path as `[backends.agy].executable`. A bare name is resolved on the
   supervisor's `PATH` and the absolute path is what the doctor, the usage poll and every
   dispatch run, since `sudo` finds a bare name on its own `secure_path` (which may not
   hold `/usr/local/bin`).
4. **Give it its own git identity and push credentials**, never yours:
   `sudo -u agy-worker -H git config --global user.name ...` and `user.email`, and a
   deploy key of its own (`sudo -u agy-worker -H ssh-keygen -t ed25519`) added to each
   repository with write access to the branches a task pushes. The worker's pushes are
   made with that key.
5. **Create the state directory** the hook roots go in, owned by you, readable by the
   user, outside every home: `sudo install -d -o me -g me -m 755
   /var/lib/claude_task_runner /var/lib/claude_task_runner/agy`. Nothing in it or above
   it may be writable by `agy-worker` (the doctor checks).
6. **Make the workspaces**: a task's `working_dir` must be a **clone** `agy-worker`
   owns, on a path it can reach (for example `/srv/agy-work/<task id>`; `sudo install
   -d -o agy-worker -g agy-worker -m 750 /srv/agy-work`). The supervisor must be able
   to read that directory and every workspace in it: grant that with an ACL that the
   user, which owns the directory, sets:
   `sudo -u agy-worker setfacl -m u:me:rx -m d:u:me:rx /srv/agy-work`. Joining the
   `agy-worker` group is not enough. The supervisor runs under your systemd user
   manager, which keeps the groups it started with, so a group you join later only
   reaches it once that manager restarts (logging out completely, or a reboot); until
   then every `agy` task fails with `the workspace /srv/agy-work/<id> cannot be
   checked: [Errno 13] Permission denied`.
   The workspace must not be a linked `git worktree` of your repository: a worktree's objects, config and hooks are in your `.git`, so write access to it is
   write access to your repository, and a hook planted there would run as you. The
   runner refuses to start a worker in a workspace that is in a linked worktree (or a
   subdirectory of one), is not a plain directory, or is not owned by the user, and says
   so. It also refuses the user's own home, a directory that holds it, a place inside
   the home's `.gemini` and the state directory (`/var/lib/claude_task_runner/agy`):
   use a subdirectory, such as `~agy-worker/work/<task id>`.
   The queue's directory is yours too: give the user only what its tasks need, and list
   your repositories in `[backends.agy].operator_repos` so the doctor checks the user
   cannot write their `.git`.

   - **Sidecars.** The runner keeps them in `<queue>/.claude_task_runner/sidecar/<task
     id>/`. The user needs `--x` on `<queue>/.claude_task_runner`, on `<queue>` and on
     each directory above it (which lets it reach those paths without listing the rest),
     read and write on the sidecar directory and everything in it, and default ACL
     entries for itself and you on the sidecar directory and every directory under it.
     The defaults are what let the supervisor write an answer into a task directory the
     worker created:

     ```bash
     setfacl -m u:agy-worker:--x <queue> <queue>/.claude_task_runner
     setfacl -R -m u:agy-worker:rwX <queue>/.claude_task_runner/sidecar
     find <queue>/.claude_task_runner/sidecar -type d -exec setfacl -d -m u:agy-worker:rwx,u:me:rwx {} +
     ```

   - **Reports.** Every directory the queue's tasks write reports to needs the same:
     read and write recursively, default entries for the user and you on it and every
     directory under it, and `--x` on each directory above it. That is more than
     `<queue>/reports` when tasks write elsewhere too (one queue also writes to
     `refharvest/reports` and to a `reports` directory deep under `from_people/`); check
     the `reports` paths the queue's prompts name. List each, as an absolute path, in
     `[backends.agy].write_roots`, so `doctor`'s `agy_access` check (step 11) writes in it
     as the user and judges its default ACL. The runner also uses the list after every
     `agy` run: as the user, it gives the files and directories the user made there (and
     in the task's sidecar directory) group read and write, which the modes its tools
     make files with leave off (`0644` from `agy`'s file tool, `0600` from a file renamed
     into place) and which the default ACL alone cannot restore. Name each directory
     itself, not a symbolic link to it, and keep its owning group to you and the user, or
     leave it not setgid: group read and write reach every member of a file's group.

     ```toml
     [backends.agy]
     write_roots = ["/home/me/queue/reports", "/home/me/refharvest/reports"]
     ```

   - **Check with a real write.** `sudo -u agy-worker test -w <dir>` can report false for
     a directory the ACL makes writable. Write a file and remove it instead:
     `sudo -u agy-worker touch <dir>/.probe && sudo -u agy-worker rm <dir>/.probe`.

   - **R.** A worker that runs R needs a library it can read: set `R_LIBS_USER` in
     `~agy-worker/.Renviron` (`sudo -u agy-worker -H sh -c 'echo
     R_LIBS_USER=/home/me/R/library >> ~/.Renviron'`), pointing at, for example, your
     own library (the first path `Rscript -e '.libPaths()'` prints for you) when it and
     the directories above it are readable by the user. Without it, the packages you
     installed for yourself are not found.

   - **Temporary files (`TMPDIR` / `/tmp` tmpfs).** On this host `/tmp` is a small
     `tmpfs` with a fixed inode ceiling (1,048,576 inodes). A worker that writes R temp
     files there (for example `rxode2` model builds, which create on the order of 13,000
     files per `Rtmp*` directory at mode `0700` owned by the worker user) quickly
     exhausts `/tmp`'s inode table and takes the whole machine down with it: every
     session on the host loses the ability to spawn shell commands (`ENOSPC`) even with
     tens of gigabytes free, and the operator cannot enumerate or clean mode-`0700`
     directories owned by another user without `sudo`. For every pool launched as a
     different Linux user (`agy.gemini`, `agy.3p`, or any other account with a separate
     `linux_user`), the runner therefore sets `TMPDIR`, `TMP` and `TEMP` to a per-task
     on-disk directory under the worker's own work root (`<work_root>/.ctr-tmp/<task>`,
     such as `/srv/agy-work/.ctr-tmp/<task>`, falling back to `<worker_home>/.ctr-tmp/<task>`
     when the work root is absent, under `/tmp`, or not owned by that user), creates it
     before launching the worker, and removes it when the worker exits. Keep the work
     root on a real disk filesystem, never on `/tmp`.

   **A queue whose tasks name worktrees of your repository** (`queue add`'s
   `[queue].working_dir_template`, `<repo>/.claude/worktrees/<id>`) sets
   `[backends.agy].workspace_template`, for example `"/srv/agy-work/{task_id}"`. A task
   dispatched to an `agy` account then runs there, not in its `working_dir`. The hooks get
   that path as `TASK_WORKING_DIR`, and it is the worker's directory, where the git
   checks and the output gate look. The task's `working_dir`, used by `claude`
   accounts, is unchanged. The path is recorded on the task's state, and a resume of
   the session runs there again. The template takes `{task_id}` only and must name an
   absolute path, or the settings do not load.

   Both pool accounts of the block (`work-agy.3p` and `work-agy.gemini`) run a task in
   the same workspace. That is safe because the block has one `linux_user`, which owns
   the clone for both. It also means that work one pool's attempt left uncommitted is
   still in the directory when the other pool's attempt runs there.

   **`worktree reclaim` removes these clones** (ADR-0034, and "Task worktrees filling
   the disk" below). Besides a task's `working_dir`, it looks at every workspace the
   task's state records, on the state and on each run. It considers one only where
   `workspace_template` puts that task's now, when no other task's directory is inside
   it or around it, and when it is a plain directory with its own `.git` directory,
   both owned by an `agy` account's `linux_user`. All its git calls, and the `rm -rf`
   that removes it, run as that user (`sudo -n -u agy-worker`), never as you. A clone
   goes when the task is `completed` and no dispatch holds it, `git status` is clean
   (apart from `[worktree_reclaim].discardable_untracked`), it has no stash, and every
   branch, tag and worktree `HEAD` in it is on a remote-tracking ref. It need not be
   merged. Those refs are read without a fetch, as the last `git push` left them, so
   a branch deleted on the remote after it was pushed still counts as pushed: delete
   a task branch on the remote only once it is merged. Its `keep` line says why one
   stays: `unpushed` (a commit on no remote ref), `dirty`, or `not_a_clone` (it is
   not where the template puts it, or not such a clone). A `partial` line is a
   workspace with no `.git`, which is what a removal cut short leaves: look at it and
   remove it by hand. Change the template and the clones at the old paths are kept
   as `not_a_clone`; those, and any whose task YAML is gone, are yours to remove by
   hand, as the user: `sudo -u agy-worker rm -rf /srv/agy-work/<id>`.

   **Rolling back** to a runner from before `workspace_template` fails on every task
   whose state records a workspace (a task an `agy` account ran with the template).
   That runner does not know the `workspace` key, so it cannot read the state.
7. **Switch the backend on and declare the account** in the queue's `claude_runner.toml`.
   The block stands for **two accounts**, `work-agy.3p` (the Claude and GPT models'
   quota pool) and `work-agy.gemini` (the Gemini pool), each with its own throttle,
   caps, pause and affinity, since the two pools have separate weekly and five-hour
   limits:

   ```toml
   [backends.agy]
   enabled = true
   executable = "/usr/local/bin/agy"
   git_guard = "~/src/claude-setup/bin/git-guard.sh"
   state_dir = "/var/lib/claude_task_runner/agy"
   operator_repos = ["~/src/my-repo"]
   workspace_template = "/srv/agy-work/{task_id}"   # when tasks name worktrees of yours
   commit_trailer = "Gemini 4 Neon <noreply@google.com>"   # who made the commit

   [[accounts]]
   name = "work-agy"
   backend = "agy"
   config_dir = "/home/agy-worker"    # the user's home: its login lives there
   linux_user = "agy-worker"
   ```

   **`commit_trailer` is what says a model made the commit.** An `agy` worker commits
   with your own git identity -- the worker runs as its own Linux user but `git` reads
   the committer from the repository and your global config -- and writes no
   `Co-Authored-By` of its own. Without this setting its work is indistinguishable in
   the history from yours and from a Claude worker's, which is how 1,176 of
   nlmixr2lib's 10,431 model files came to be unattributed. Set it to the model the
   pool serves; `doctor`'s `agy_commit_trailer` check WARNs while it is unset.

   It is applied by a `prepare-commit-msg` hook written into the account's read-only
   hook root, which the worker's `core.hooksPath` points at, **not** by a
   `commit.template`: git ignores the template for `git commit -m`, and an agent always
   commits with `-m`, so a template would be configured, correct and never applied. Two
   consequences worth knowing. The worker's clone runs no repository hooks of its own
   while this is set (an `agy` workspace is a clone the pre-dispatch hook made, so
   there are normally none to lose). And the trailer is added to merge commits the
   worker makes as well as to its own, which is right -- it made them -- but means a
   consolidation merge run by you, in your own checkout, carries no trailer, because
   none of this reaches a shell you start yourself.

   **The account's throttle policy** (`runner-account.toml`: its `max_concurrency` and
   `[dispatch_pct.*]` overrides) is read from below `<state_dir>`, in the directory you
   own, not from the user's home: that home may be one the supervisor cannot enter, and the
   worker should not be able to write the policy that throttles it. Each pool account looks
   first for its own file (`<state_dir>/work-agy.gemini/runner-account.toml`,
   `<state_dir>/work-agy.3p/runner-account.toml`), and falls back to the block's shared
   file (`<state_dir>/work-agy/runner-account.toml`) when its own directory has no
   `runner-account.toml`; without either file, the defaults apply (`max_concurrency` 1).
   For example, to give the Gemini pool its own concurrency cap while leaving `work-agy.3p`
   on the shared block file or defaults:

   ```sh
   printf '[concurrency]\nmax_concurrency = 2\n' > /var/lib/claude_task_runner/agy/work-agy.gemini/runner-account.toml
   ```

8. **Change the queue's pre-dispatch hook** to make a clone, not a worktree, for an `agy`
   task. The runner gives the hook the environment `TASK_ID`, `TASK_WORKING_DIR` (where
   it expects the workspace: `workspace_template`'s path when it is set),
   `TASK_SOURCE_WORKING_DIR` (the task's own `working_dir`, the same as
   `TASK_WORKING_DIR` when there is no template), `TASK_BACKEND` (`claude` or `agy`),
   `TASK_ACCOUNT` and `TASK_LINUX_USER` (empty for your own user). A sketch, to adapt, that borrows
   objects from a mirror the user can read and never write, and pushes with the user's
   credentials:

   ```sh
   # In the pre-dispatch hook, before the worktree logic:
   if [ "${TASK_BACKEND:-claude}" = "agy" ]; then
     as() { sudo -n -u "$TASK_LINUX_USER" "$@"; }
     if [ ! -d "$TASK_WORKING_DIR/.git" ]; then
       as git clone --reference-if-able /srv/agy-work/mirrors/repo.git \
           git@github.com:org/repo.git "$TASK_WORKING_DIR"
       as git -C "$TASK_WORKING_DIR" checkout -B "claude/$TASK_ID" origin/main
     fi
     exit 0
   fi
   ```

   The mirror (`git clone --mirror`, updated by you) is world-readable and written only
   by you. If the hook still makes a worktree, the dispatch is refused with the
   reason above, so isolation never breaks silently.

   **Any hook that runs git in that clone must run it as `TASK_LINUX_USER`**, never as
   you: the clone's `.git/config` is the user's to write, and git runs the commands it
   names (`core.fsmonitor`, hooks, an external diff), which would then run as you. The
   post-dispatch hook gets `TASK_BACKEND`, `TASK_ACCOUNT` and `TASK_LINUX_USER` too, for
   this. The runner's own git calls on the clone (the HEAD snapshot before the run, and
   the checks after it for a new commit, uncommitted paths and unpushed commits) already
   run as that user; when they cannot, the dispatch is deferred or the run is failed as
   `workspace_git_failed`, with git's message, instead of the run being called complete.
9. **Run the live tests as the user, and see the guard ones pass, before the account is
   enabled on any queue.** They send fixed trivial prompts from an empty directory, and
   nothing from a repository. With `agy` on the user's PATH:

   ```sh
   CTR_RUN_LIVE_TESTS=1 CTR_AGY_TEST_USER=agy-worker \
     CTR_GIT_GUARD=~/src/claude-setup/bin/git-guard.sh \
     pytest -m live tests/unit/test_agy_live.py -rs
   ```

   `agy` is then run as `agy-worker`, so what is tried is the guard under the isolation
   the runner requires: a force-push is denied, a `hooks.json` in the workspace (of the
   guard's name or another) does not replace the guard's, the worker cannot write its
   root, and the user can read the root and not write it. Nothing about the guard may be
   skipped for want of the user (`-rs` lists the skips; "the model did not attempt" is a
   skip to run again, not a pass). Do the same after an `agy` update.
10. Choose the order the backends are tried in, if you want one. With no
   `backend_order`, the least-utilised account that may take a task wins:

   ```toml
   [dispatch]
   backend_order = ["claude", "agy"]
   ```

   means a native `claude` account takes a task while one can, and an `agy` account
   when they are throttled, paused, at capacity or unread.
   A task's prompt goes to `agy` (provider `google`) only when a data rule allows it:
   with no `[queue].default_data_rule` a task may go to `anthropic` only. See "Model
   tiers and data rules" below.
11. Run `claude-task-runner doctor`: it checks the binary (and that the user can run it),
    that every model row is one `agy models` lists, that the guard passes its self-test
    (one harmless command allowed, one forbidden command denied), and `agy_isolation`:
    that `sudo -n -u agy-worker true` works, and then, as the user, that it can read the
    hook roots and cannot write them or any directory above them up to `/`, the
    interpreter, shell and `agy` binary the hook runs, or anything under the repositories
    in `operator_repos` (which must not be empty), and cannot read your credentials. A
    check that could not be made is a FAIL, not a warning. It also runs `agy_access`, which
    checks what you and the user share. As the supervisor, it lists the directory that
    holds the workspaces (`workspace_template`) and each workspace in it. When one cannot
    be listed, it names the directory on the way that refused, with the ACL its owner can
    set, and a group you joined that the running supervisor does not have. With no
    `workspace_template` this part does not apply. As the user, it writes and removes a
    file in the queue's sidecar directory, in its newest task directory, and in each
    directory named in `[backends.agy].write_roots` (a real write, never `test -w`); a
    probe that cannot be run is a FAIL. It also checks that each of those directories,
    and each task directory under the sidecar directory, has a default ACL that lets each
    of you read, write and enter what the other makes there. A file gets the default ACL
    with its maker as owner and the maker's group (the directory's, when it is setgid), so
    the owner entry never shares it: it takes a named user entry or a group entry, through
    the mask, and your groups are those the running doctor has. Run as root, the doctor
    judges no ACL and warns. The mode a tool asks for still caps a new file's ACL mask:
    `agy`'s file tool makes files `0644`, which you could read but not write, and a file
    renamed into place from a temporary file (as a sidecar request can be) is `0600`,
    which you could not even read. After every `agy` run the runner gives the worker's own
    files under `write_roots` and the task's sidecar directory that changed since the run
    began group read and write (and its directories group read, write and search), as the
    worker, within 60 s for all of them. The check warns, with a count, a few names and
    the command to run by hand, about worker files you still cannot read and write: ones made before this, or by a run whose
    repair failed or ran out of time (the supervisor's log has a WARNING for that); it
    looks at up to 20000 files per directory and says when it stopped. Name every
    directory the queue's tasks write reports to in `write_roots`, each as an absolute
    path to the directory itself, not a symbolic link to it (the check fails a link): left
    empty, the reports are not checked, and the check is a WARN.

    Group read and write reach every member of a file's owning group where the file has no
    ACL of its own. So the owning group of each `write_roots` directory must hold only you
    and the `agy` user, or the directory must not be setgid (then what the worker makes
    there takes the worker's own group). The check warns about a setgid directory whose
    group has anyone else in it. Then `account list` shows both pool accounts and their backend.

**What a task needs, and why one is refused.** `account list` and the dispatch log say
why an account was not used for a task:

| Reason | Meaning | What to do |
|---|---|---|
| `effort_unsupported` | `agy` serves the model at `low`, `medium` and `high` only (`claude-opus-5-5`, `claude-sonnet-5-5`), and `xhigh`/`max` is never replaced by another effort. | Give the task a served effort, or choose to map it: `[backends.agy.models.claude-opus-5-5.effort_map]` with `xhigh = "high"`. |
| `model_unsupported` | No row names the model, or the model draws on the other quota pool. | Add a `[backends.agy.models.<name>]` row. |
| `capability_missing` | The task needs `git_guard` or `skills` (the default is both) and the account cannot give it: no `git_guard` set, a guard that fails its self-test, or a skill missing from `skills_source`. | Fix what the reason names, or set `needs_capabilities: []` in a task that needs neither. |
| `unsupported_task_field` | The task's `allowed_tools` names a Claude Code tool that `[backends.agy.claude_tools]` has no row for, or whose row grants only tools `guard_allowed_tools` leaves out (the reason names it). | Add a row mapping it to `agy` tools, or to `[]` to say it is not available on `agy`; or leave the task to `claude`. |
| `data_rule_refused` | A data rule on the task (or the queue's default) does not allow the account's provider, or no rule is set and the provider is not `anthropic`. | Name a rule that allows it, or leave the task where it may go. |

**A task's `allowed_tools` on `agy`.** The Claude Code tool names a task lists are
honoured through `[backends.agy.claude_tools]`, which maps each name to the `agy` tools
that do the same job. As with `claude`, the names add grants and never take any away.
The defaults cover `Read`, `Edit`, `Write`, `Bash`, `Grep`, `Glob`, `WebFetch` and
`AskUserQuestion`:

- `Bash` lets the worker run **any** command (a `command(*)` rule added to that
  dispatch's `--settings`, after `allow_commands`). Every command still goes through the
  guard and your `git-guard.sh`, so `git rebase` and a force-push stay denied.
- `Read`, `Grep`, `Glob`, `Edit` and `Write` map to `agy`'s file and search tools, which
  need no rule.
- `WebFetch` maps to nothing. `agy`'s URL tool (`read_url_content`) needs a
  `read_url(<domain>)` grant for each domain, `agy`'s own guidance is never to grant it
  with a wildcard, and the guard has no rules for its arguments. A worker with `Bash` can
  still fetch with `curl`, which the guard and `git-guard.sh` judge like any command.
- `AskUserQuestion` maps to nothing: it has no meaning in a headless run, on `claude`
  either.

A row of your own replaces that name's default, and `[]` says the tool is not available
on `agy`:

```toml
[backends.agy.claude_tools]
Bash = []                  # no command beyond allow_commands for any task
NotebookEdit = ["edit_file"]
```

A row may name only tools in `guard_allowed_tools`, or the settings do not load. A task
that lists a name with no row is refused (`unsupported_task_field`), never run without it.
So is a task that lists a name whose row grants only tools the guard does not let
through: with `run_command` and `command_status` taken out of `guard_allowed_tools`, a
task listing `Bash` is refused rather than started to have every shell call denied.

**Pinning.** `account: work-agy.3p` in a task pins it to that pool's account.

**A task the provider's content filter blocks.** When `agy` ends a run with `A response
attempt was blocked by content safety filters`, the provider refused the prompt, and it
would refuse it again. The run is recorded as `provider_refused` and does not count
toward the circuit breaker; the task goes back to `pending` with no session (the
blocked conversation is never resumed), and its state records the refusal under
`provider_refusals`: the backend, the account's quota pool and the model. Routing then
gives the task to no account with that backend, pool and model, so it goes to another
pool or to a `claude` account its tier names. When none is left it is deferred
(`no backend can serve this task:`, naming each refusal); see "A task stays
`deferred`". `claude-task-runner queue forget-refusals <task_id>` forgets them.

**Limits.** A skill written for Claude Code may name Claude's tools. The backend
delivers the skills and the hook; whether a skill behaves the same in another
harness is for the skill's author. A script file a worker writes and runs is judged by
its command line, not its contents (the same as under Claude Code).

## Running an `agy` account's workers through an agent

With an agent (ADR-0048), the supervisor no longer starts an account's workers. An agent
process, running as a user of its own, takes each attempt on a **lease** over HTTPS,
runs the worker as the account's user in a systemd unit with a deadline, sends its
output back with every renewal, and pushes the worker's branch itself. The supervisor
keeps the queue, the pre-dispatch hook (which still prepares the workspace), the caps
and the record of every run. A supervisor restart no longer touches a running worker: the
agent keeps it, and the new supervisor reloads the lease. The agent runs on the
supervisor's own host for now, and serves `agy` accounts only; `claude` accounts keep
being started by the supervisor.

Three users take part: you (`me`, running the supervisor), the agent's user
(`ctr-agent`) and the worker's user (`agy-worker`, as set up in "Adding an `agy`
account"). The agent's user holds the key, the journal and the push credentials, which
the worker cannot read.

**Steps:**

1. **Create the agent's user** with no password: `sudo adduser --system --group
   --home /var/lib/claude-task-runner-agent ctr-agent`. Its home holds the journal and
   must not be a tmpfs (`journal_dir`).
2. **Let the agent act as the worker's user**, passwordless and only as it: a line in
   `/etc/sudoers.d/ctr-agent` such as `ctr-agent ALL=(agy-worker) NOPASSWD: ALL`. The
   workers are transient services of that user's systemd manager, so it must run with
   no login: `sudo loginctl enable-linger agy-worker`.
3. **Make the run directory** both users reach: a group they share, and a directory the
   worker's user owns with mode 2750, under the workspace root:
   `sudo groupadd ctr-runs; sudo usermod -aG ctr-runs ctr-agent; sudo install -d -o
   agy-worker -g ctr-runs -m 2750 /srv/agy-work/.ctr-runs`. Each worker's output, exit
   status and push bundle go there.
4. **Make the supervisor's certificate**, owned by you, its key mode 600:
   `openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 825
   -subj /CN=ctr-supervisor -keyout ~/.config/ctr-agent-api/key.pem
   -out ~/.config/ctr-agent-api/cert.pem`. The agent trusts no certificate
   authority: it pins this certificate by its SHA-256, which
   `openssl x509 -in ~/.config/ctr-agent-api/cert.pem -outform der | sha256sum` prints. During a rotation,
   give the agent both pins.
5. **Make the agent's key**, as the agent's user:
   `sudo -u ctr-agent claude-task-runner agent-key new picasso-agy --key-file
   /var/lib/claude-task-runner-agent/agent.key`. It writes the key (mode 600) and prints
   the `[[agents]]` entry with the key's SHA-256; the supervisor keeps only that digest.
6. **Switch the API on and declare the agent** in the queue's `claude_runner.toml`:

   ```toml
   [agent_api]
   enabled = true
   listen = "127.0.0.1"
   port = 8443
   cert_file = "~/.config/ctr-agent-api/cert.pem"
   key_file = "~/.config/ctr-agent-api/key.pem"

   [[agents]]
   name = "picasso-agy"
   key_sha256 = ["<the digest agent-key new printed>"]
   accounts = ["work-agy"]
   ```

   An account named here is never started by the supervisor again; an `agy` block's
   name stands for both its pool accounts. The lease timings (`lease_ttl_s` 900,
   `renew_interval_s` 30, `kill_margin_s` 60, `regrant_grace_s` 60, `max_restarts` 3,
   `offer_timeout_s` 120) rarely need changing. A change to `[agent_api]` or
   `[[agents]]` takes effect when the supervisor next starts, not on a reload.
7. **Write the agent's settings**, readable by `ctr-agent`, for example
   `/etc/claude-task-runner-agent/agent.toml`:

   ```toml
   # agent.toml
   name = "picasso-agy"
   supervisor = "127.0.0.1:8443"
   pins = ["<the certificate's SHA-256>"]
   key_file = "/var/lib/claude-task-runner-agent/agent.key"
   journal_dir = "/var/lib/claude-task-runner-agent/journal"
   worker_user = "agy-worker"
   workspace_root = "/srv/agy-work"
   runs_dir = "/srv/agy-work/.ctr-runs"
   accounts = ["work-agy.3p", "work-agy.gemini"]
   slots = 2

   [push]
   remotes = ["git@github.com:org/repo.git"]
   branches = ["claude/*"]
   ```

   `accounts` names the pool accounts, as `account list` shows them. The agent runs
   each worker where the supervisor's dispatch puts it, `[backends.agy].workspace_template`
   when it is set, so set that template under `workspace_root`
   (`"/srv/agy-work/{task_id}"` here): the agent removes a finished task's workspace
   only when it lies under `workspace_root`, and leaves any other in place with an ERROR.
8. **Give the agent's user the push credentials** (a deploy key of its own, with write
   access to the branches `branches` allows). The agent pushes a worker's branch only
   to a remote in `remotes`, never with force, and only on a renewal the supervisor
   acknowledged moments before. The worker's own user needs no push credentials.
9. **Start the supervisor, then the agent** as a system service of its user:

   ```ini
   [Service]
   User=ctr-agent
   ExecStart=/usr/local/bin/claude-task-runner agent run --config /etc/claude-task-runner-agent/agent.toml
   Restart=on-failure
   ```

   It exits 78, and says why, when its settings or key cannot be used (the key file
   must be the agent user's own and readable by no one else), when `journal_dir` is on
   a tmpfs (the journal must outlive a reboot), when `worker_user` does not exist, or
   when the host's boot id cannot be read. The supervisor's
   log then has the agent's hello (`... said hello: 2 slot(s), 0 lease(s) to settle`),
   and a line for each attempt it is granted.

**What changes for a task.** Its runs have no pid. Its stream log is written by the
supervisor from what the agent sends, about every `renew_interval_s`, so `queue show`
lags the worker by that much. A cap stops the worker at the next renewal. The lease file
`<queue>/.claude_task_runner/leases/<id>.json` exists while an agent holds the task, and
after the push until the run is recorded; the silent-orphan reaper and the restart
recovery leave a `running` task to its lease when that file is of the task's current
attempt. A supervisor that stops while an attempt is on offer, before an agent takes it,
leaves the task `running` with no lease; the reaper recovers it as for any worker that
did not start, and that attempt counts.

**Changing `[agent_api]` or `[[agents]]`** takes a supervisor restart: a SIGHUP reload
keeps the ones the supervisor started with, with a WARNING, and applies the rest.

## A run failed with `lease_ended`

**Symptom:** a run of a task an agent serves has stop reason `lease_ended`, and its
error says why:

| Error | Meaning |
|---|---|
| `its lease expired: no renewal for 900 s` | The supervisor heard nothing from the agent for `lease_ttl_s`. The agent's deadline stopped the worker `kill_margin_s` before that, without the agent. |
| `its lease released: workspace_unusable: ...` | The workspace the pre-dispatch hook prepared was not there when the agent came to start or restart the worker. |
| `its lease released: restart_failed: ...` or `its lease released: restart refused: ...` | The worker was gone (an agent or host restart) and could not be started again: the account was paused or throttled, the attempt had used its `max_restarts`, or the supervisor had asked for the worker to stop. A cap reached before the restart is recorded as the cap, not as `lease_ended`. |
| `its lease released: terminate_failed: ...` | The agent could not stop the worker. The task is **held**: it is not offered again until the agent reports the worker gone. |
| `the agent stopped the worker at its deadline` | The agent's deadline passed with no acknowledged renewal. |
| `the agent stopped the worker: its lease was no longer current` | The supervisor answered a renewal with `stale_lease`. |
| `its lease was expired at a restart` | The supervisor was down for longer than `lease_ttl_s - kill_margin_s` after the lease's last renewal, so the agent's deadline had stopped the worker. |
| `the agent stopped the worker at the supervisor's request` | The supervisor asked for the stop: no run of this attempt was left for it to record after a restart, its stream log could not be opened, or its dispatch thread failed (the supervisor's log says which). |

**Cause and steps:** the run counts toward the circuit breaker, and the task is
dispatched again; an expired lease is not offered again for `regrant_grace_s`, and
until then the dispatch is deferred. For an expiry, look at the agent's log
(`journalctl -u <its unit>`) for why it stopped renewing: it could not reach the
supervisor (`renewal not acknowledged`), or it was down.

A held task stays deferred, saying `its worker could not be stopped on agent ...`. Stop
the unit by hand, as the worker's user: `sudo -u agy-worker XDG_RUNTIME_DIR=/run/user/$(id
-u agy-worker) systemctl --user stop ctr-worker-<id>-a<attempt>-r<restarts>`
(`systemctl --user list-units 'ctr-worker-*'` lists them). The agent reports it gone
within a tick and the task is free. If the agent will not come back, stop the supervisor,
delete `<queue>/.claude_task_runner/leases/<id>.json`, and start it again.

## The agent API is not started

**Symptom:** the supervisor's log at startup says `the agent API is not started: lease
record(s) cannot be read: <file> (<why>)`, and the accounts agents serve take no work.

**Cause:** a lease record under `<queue>/.claude_task_runner/leases/` is not valid. It
may stand for a worker that still runs, so the supervisor does not guess: it starts
without the API, and the reapers leave that task alone.

**Steps:** on the agent's host, see whether the task's worker runs (`systemctl --user
list-units 'ctr-worker-<id>-*'` as the worker's user, as above) and stop it if it does.
Then stop the supervisor, move the file out of the `leases` directory, and start the
supervisor again.

## Model tiers and data rules

A task can ask for a level of model instead of one model, so that any model of that
level on any backend may serve it (ADR-0046). A data rule says which providers may see a
task's prompt (ADR-0047 section 4). The runner ships no tiers and no rules: both are the
queue's `claude_runner.toml`.

```toml
[model_tiers.strong]
rows = [{ backend = "claude", model = "claude-opus-5-5" },
        { backend = "agy",    model = "claude-opus-5-5" },
        { backend = "agy",    model = "gemini-4-neon" }]

[model_tiers.standard]
rows = [{ backend = "claude", model = "claude-sonnet-5-5" },
        { backend = "agy",    model = "gemini-4-hydrogen", effort = { high = "xhigh" } }]

[data_rules.licensed-pdf]
providers = ["anthropic", "google"]

[queue]
model_as_tier = { "claude-opus-5-5" = "strong", "claude-sonnet-5-5" = "standard" }
default_data_rule = "licensed-pdf"
```

**Which row serves.** Accounts are grouped by `[dispatch].backend_order`; within a
group the earliest row with an account that can take the task now wins, and among the
accounts of one row the least utilised. So the `strong` task above runs Opus on a native
account while one can, then Opus through `agy`, then Neon. Reorder the rows to trade
quality against throughput, or give the tier `order = "utilisation"` (next to its
`rows`) to send each task to the least-used account that serves any row, within the
`backend_order` group. A row's `effort` table maps the task's effort (`high` runs
Hydrogen at `xhigh`); the backend still refuses an effort it does not serve.

**What a task asks for**, the first that applies: `model` with `pin_model: true`; `tier`;
`model` mapped by `[queue].model_as_tier`; `model` as written; `[queue].default_tier`;
`claude-opus-5-5`. `model_as_tier` is how tasks that already name a model reach other
backends without being edited; a model it does not name runs as before. `queue add
--tier strong` writes a tier, `--model ... --pin-model` a pinned model, and with neither
the task names no model at all.

**Sessions.** A task's session resumes on the account that made it, and a tiered task
resumes it only with the model and effort that made it (`session_model`,
`session_effort` in its state). Until that account can take it, it waits, or starts
fresh once `[dispatch].affinity_ttl_seconds` passes. Each run record names the tier asked
for and the backend, model and effort that ran.

**A task held for its tier or its data rule** is `deferred` with one of these reasons,
and is released the first tick after the configuration serves it (`kill -HUP` the
supervisor after editing `claude_runner.toml`):

| Reason | Meaning | What to do |
|---|---|---|
| `tier_undefined` | The task's tier (its own, `model_as_tier`'s or `default_tier`) is not a `[model_tiers.<name>]`. | Define it, or fix the task's `tier`. |
| `tier_unserved` | No row of the tier names a backend of a configured account that serves the row's model and effort on one of its pools; each row's reason is named. | Add an account or a row, or fix the row. |
| `data_rule_refused` | No account's provider is allowed by every rule on the task, or a rule it names is not defined. | Define the rule, or add an account of an allowed provider. |

**An account no default reaches.** With no `[queue].default_data_rule` a task may go to
`anthropic` only, so every `agy` account takes no task that names no data rule. The
doctor's `data_rules` check warns naming each such account, and the supervisor logs the
same at start. To let `agy` take the queue's tasks:

```toml
[data_rules.cloud]
providers = ["anthropic", "google"]

[queue]
default_data_rule = "cloud"
```

`queue add` refuses the first two and an undefined rule. `[queue].model_as_tier`,
`default_tier` and `default_data_rule` must name defined tiers and rules, or the settings
do not load.

**No rollback past tiers.** A runner with tiers writes each task's state file at
`schema_version: 3`, since the state records the model and effort every attempt ran
with. A runner from before tiers reads version 2 only. It refuses each such file with
`schema_version=3 does not match supported version 2`, and so it does not run those
tasks. Once a queue has run under tiers, keep the runner at tiers or later. The task
files are not affected: one that names no tier, `pin_model` or data rule reads as before.

## A run failed with `guard_tampered`

**Symptom:** a task's last run has `stop_reason: guard_tampered`, and `account list`
shows its `agy` account paused.

**Cause:** a hook root of the account (`<state_dir>/<account>/root-<digest>`, by default
under `/var/lib/claude_task_runner/agy`) is read-only and named by a digest of its
content, which includes the guard, the copy of `git-guard.sh`, the guard's configuration
and the skills; its `hooks.json` is checked against the text a build writes. After the run it was not as built: a file was changed, added or
removed. The worker ran its later tool calls under another guard, so the run is
failed and the account is paused.

**Steps:**
1. Read the run's `error`: it says what differs.
2. Find what the worker did (`logs/<task_id>/`), and decide whether the guard held
   (the guard denies a write to its own root, so a change means something got
   past it, which is a finding to report).
3. Check that the `agy` user cannot write the root (`claude-task-runner doctor`,
   `agy_isolation`): if it could, fix the ownership first. Then remove the changed
   root (`chmod -R u+w`, then delete it) and
   `claude-task-runner account resume <account>`. The next dispatch builds a fresh one.

## The doctor says `backends` is out of date

**Symptom:** `claude-task-runner doctor` warns that the installed entry-point
metadata lacks the built-in backend `claude`.

**Cause:** the package was updated (`git pull` on an editable install, or a copy
over the installed files) without being reinstalled. Python records a package's
entry points when it is installed. The runner loads its built-in backends from a
table that matches `pyproject.toml`, so nothing stops, but a backend that a plugin
package registers is found only from fresh metadata.

**Steps:**
1. Reinstall the package the way it was installed: `pipx reinstall
   claude-task-runner`, or `pip install -e .` in the checkout for an editable
   install.
2. Restart the supervisor, and run `claude-task-runner doctor` again.

## A task stays `deferred`

**Symptom:** `claude-task-runner queue states --status deferred` lists a
task that does not run.

**Steps:**
1. Read the `deferred_reason` line printed under the task.
   `claude-task-runner queue show <task_id>` prints it for one task.
2. The start of the reason says what parked the task:
   - `readiness hold:` — a `requires` element is missing, or a required
     file cannot be checked (ADR-0030). The
     task goes back to `pending` on the first tick after it appears.
     `queue show` also lists the unmet elements, checked live.
   - `invalid effort:` — the queue's `[effort_levels]` does not accept the
     task's (model, effort) pair (ADR-0010). Fix the task's model or effort,
     or add the pair to `[effort_levels]` and send the supervisor SIGHUP.
     The task goes back to `pending` on the next tick.
   - `no backend can serve this task:` — the backend of the account the task was
     dispatched to cannot give a capability the task needs (`needs_capabilities`,
     which defaults to `skills` and `git_guard`), and the reason names it and why
     (ADR-0045). The task is never run without it. Give the capability to the
     backend, or set `needs_capabilities` in the task file to what it really
     needs (an empty list for a task that needs neither). It goes back to
     `pending` on the next tick. When the reason names a refusal (`agy pool
     '3p' refused model 'claude-opus-5-5' at ...`), a provider's content filter
     blocked the task, and every account its tier or pin could reach uses a
     provider that refused it (see "Adding an `agy` account"). Add a tier row on
     another provider, change the task's prompt, or run `claude-task-runner queue
     forget-refusals <task_id>` to let those providers try again; the task goes
     back to `pending` on the next tick.
   - `missing dependency:` — the task's `depends_on` names a task id that
     has no task file in `todo/` and whose state is not `completed`,
     `running` or `possibly_hung`, so it can never complete (ADR-0036).
     Either no task has the id, or only a state file is left from a task
     whose YAML was renamed or deleted: the supervisor dispatches only
     tasks in `todo/`. The reason lists the ids, and the supervisor log
     has a WARNING, `parking task <id> as deferred: missing dependency:
     ...`, from when the task was parked. Fix the id in the task's
     `depends_on` (to the renamed task's new id, or remove it), or create
     the missing task in `todo/`. The task goes back to `pending` on the
     next tick, then waits for the dependency to complete if it now exists.
   - `unmeetable dependency:` — the task's `depends_on` names a task that
     exists but cannot complete while nothing changes (ADR-0036): the task
     itself (`(the task itself)`), a task in a dependency cycle with it
     (`(in a dependency cycle among a, b, c and 4 more)`, the cycle's first
     three tasks and how many more; `queue holds --json` lists them all
     under `dependency_cycles`),
     or a task stopped by its circuit breaker (`(failed_circuit_breaker)`).
     The supervisor log has a WARNING from when the task was parked, which
     says what to do. Drop the task's own id from its `depends_on`, break
     the cycle by removing one `depends_on` entry along it, or remove the
     dependency on the stopped task. To run the stopped task again instead,
     fix the cause of its failures, then edit
     `<queue>/.claude_task_runner/state/<id>.yaml` from `status:
     failed_circuit_breaker` to `status: pending`: no `queue` command
     resets a circuit breaker (`queue force-dispatch` refuses that status,
     and `queue restart-fresh` clears only the session). Its failed runs
     stay in `runs`, so one more failure trips the breaker again. The held
     task goes back to `pending` on the next tick. Every task of a cycle is
     parked, each naming the member it depends on; a task that only
     depends on a member waits under `depends_on`.
   - `pre-dispatch hook deferred (exit 1):` — the pre-dispatch hook asked
     to wait, and the rest of the reason is its stderr (ADR-0026). Once the
     `next_eligible_at` printed below the reason has passed, the supervisor
     tries the task again and runs the hook again. The wait doubles with
     each exit 1 in a row (ADR-0042): `[failure_classifier].deferral_recheck_cooldown_s`
     (15 minutes by default) after the first, then 30 minutes, an hour and
     so on, up to `deferral_recheck_max_cooldown_s` (by default a day, or
     the cooldown when that is longer). A worker that starts for the task
     resets it. `queue force-dispatch <id>` runs the hook at once when you
     know the wait is over. When the task's state changes while the hook
     runs (a hook that writes its own task's state does that), the start is
     refused and the supervisor files the request again, up to
     `[dispatch].force_dispatch_max_refiles` times in a row (3 by default);
     then the log says `request dropped` and you force it again once the
     cause is fixed.
   - `input hold:` — the pre-dispatch hook exited 66: the task is blocked on
     the files the reason lists (ADR-0042), missing or present but bad. The
     supervisor skips the task without running the hook or taking a slot,
     and releases it to `pending` the first tick after one of those files
     appears, changes or disappears; a file touched without its contents
     changing keeps the hold. The rest of the reason is the hook's stderr.
     Supply or replace the file, and the task runs. If the blocker cleared
     without the file changing (an acquisition row closed by hand),
     `claude-task-runner queue release <id>` releases it; the hook runs
     again at its next dispatch and holds it again if it still applies.
     `queue holds --json` lists each with its files under `input_holds`.
     A file that arrived or changed while the hook ran (its ctime is that
     late) is released at the next check, logged as `changed while the
     hook ran`, so the hook judges it again. On a filesystem whose ctimes
     lag the supervisor's clock by more than a second, such a file can be
     missed and the hold keeps waiting: `queue release <id>` ends it. A
     hook must not write the files it names.
   - `review hold:` — the pre-dispatch hook exited 79: it says the task is
     not needed (on the nlmixr2lib queue, the paper is already extracted),
     and the reason is its `NOT_NEEDED:` text. The supervisor never
     releases it. Check the reason; remove the task's YAML from `todo/` if
     it is indeed not needed, or run `claude-task-runner queue release
     <id>` to let it dispatch again (the hook then runs again and may hold
     it again).
   - `cannot start the worker:` — the supervisor could not start `claude`
     for the task: the `claude` binary is not on PATH, the account's
     `config_dir` does not exist or names an unknown `~user`, `sudo` is
     missing for the account's `linux_user`, or the task's `working_dir`
     cannot be expanded or does not exist (the pre-dispatch hook did not
     create it). The supervisor log has the same text as an ERROR, `task
     <id>: cannot start the worker: ...; deferred, next try in N s`, and
     the stop reason is `worker_start_deferred`. No attempt is counted and
     the circuit breaker is not fed. Fix the cause; the supervisor tries
     again once `next_eligible_at` has passed
     (`[failure_classifier].deferral_recheck_cooldown_s`, 15 minutes by
     default), and the task runs. The cooldown is checked once a tick, and
     the next tick's selection comes a little more than one
     `[usage].poll_interval_s` after the deferral, so the settings refuse a
     cooldown under two poll intervals: one would have passed by then and
     the task would be tried every tick.
   - Anything else was written by hand. The supervisor treats the task as
     ready again once its `next_eligible_at` has passed, or at once when it
     has none. Write the time in UTC with an offset
     (`2026-10-15T12:00:00+00:00`): one with no offset never passes, and the
     task is held as `next_eligible_at_without_timezone` until it is fixed.

## The pre-dispatch hook's exit codes

The hook (`[hooks].pre_dispatch_command`) runs before each dispatch, and its
exit code says what the runner does (ADR-0026, ADR-0042):

| exit | meaning | stdout must carry | the runner |
|---|---|---|---|
| 0 | ready | nothing | starts the worker |
| 1 | wait a while | nothing | parks `deferred`; retries after a cooldown that doubles per exit 1 in a row |
| 66 | blocked on input files | `BLOCKED_ON: <absolute path>`, one line per file | parks on an input hold until a named file appears, changes or disappears |
| 79 | not needed | `NOT_NEEDED: <reason>` | parks on a review hold until `queue release` |
| other, or a timeout | hard failure | | records a failed run, counted toward the circuit breaker |

Write the marker lines to stdout, at the start of the line, exactly as
shown; write the human-readable message to stderr as before. A 66 without a
valid `BLOCKED_ON:` line (none, a relative path, a path ending in a space
or tab, `BLOCKED_ON:/x` without the space) or a 79 without a `NOT_NEEDED:`
reason is a hard failure: the run's error says what was missing, and the
supervisor log has an ERROR `the pre-dispatch hook broke its exit-code
contract`. Paths are normalised (`/q/./a` is `/q/a`) and each counted
once. Name the file the task
reads, not a register that names it: the hold is released when that file
changes. ADR-0042 has the change the nlmixr2lib queue's hook needs.

After a turn-back the supervisor reuses the freed slot before its next tick,
up to `[dispatch].refill_passes_per_tick` extra passes (5 by default; `0`
waits for the tick). A WARNING `the pre-dispatch hook turned back the
dispatches of all N refill passes since the last tick` means the hook turned
back everything the supervisor tried in a whole tick: look at the reasons in
`queue holds`. Tasks the hook has turned back dispatch after every task it
has not (within a priority), least recently turned back first, which `queue
list --order-by-dispatch` shows. `/runner-status` says how many of the last
50 dispatches the hook turned back.

## Nothing dispatches, but an account has room

**Symptom:** No task has been dispatched for hours or days, nothing is in
flight, and `claude-task-runner supervisor status` shows an account that is
not paused or throttled.

**Steps:**
1. Confirm the supervisor is still ticking: `claude-task-runner supervisor
   status` reports it alive, and `<queue>/.claude_task_runner/supervisor.json`,
   which it rewrites every tick, was modified within the last poll interval
   or two. The log line below cannot show that on its own, since it is
   logged only when something changes.
2. Run `claude-task-runner queue holds --queue <queue>`. It runs the
   supervisor's own task selection once, without changing anything, and
   says which tasks can start as soon as an account has a free slot and
   what holds each of the rest now, in the categories below. Nothing
   eligible, with every unfinished task held, is a drained queue. Tasks
   eligible while an account has room but nothing runs is step 5.
3. The supervisor's log has the same breakdown from when the queue last ran
   dry. Find the last line about eligible tasks in it
   ([where the log goes](architecture.md#supervisor-log-and-drift-evidence)),
   e.g. `journalctl --user -u claude-task-runner | grep 'eligible tasks' | tail -1`.
   If it reads like

   ```
   no eligible tasks: 329 unfinished held (block_dispatch 178, readiness_missing_file 128, unanswered_sidecar 18, depends_on 3, deferred_cooldown 1, possibly_hung 1)
   ```

   then as of that line's timestamp the queue was drained, not stuck:
   every unfinished task in `todo/` was held. Completed tasks are not
   counted. The line is logged when the queue runs dry (and on the first
   such tick after a supervisor start), then again only when a count
   other than `in_flight` changes, so it can be days old on a quiet
   queue; step 1 is what shows the supervisor is still at work since. If
   the last line is `eligible tasks available again: N` instead, tasks
   were eligible at that tick.
4. Each count names what holds those tasks:
   - `block_dispatch` — a `"block_dispatch": true` row for the task, in `task`
     or `task_id`, in the `[dispatch].dispatch_block_file` (ADR-0029). Remove
     the row to release it, under the register's lock (`<file>.lock`, ADR-0043)
     if a queue script may be writing it.
   - `readiness_missing_file`, `readiness_unreadable_file`,
     `readiness_awaiting_sidecar_response` — an unmet `requires` element
     (ADR-0030); see "A task stays `deferred`". `unreadable_file` is a
     required file whose existence could not be checked (a directory
     without search permission, a path that is too long, a stale network
     mount): it may well exist. The supervisor log has a WARNING with the
     error, once per task and path. A task with unmet elements of more than
     one kind is counted once, under their kinds sorted and joined by `+`,
     as `readiness_awaiting_sidecar_response+missing_file`.
   - `unanswered_sidecar` — see "Sidecars piling up".
   - `depends_on` — a task named in `depends_on` has not completed. It
     exists: it has a task file in `todo/`, or its state is `running` or
     `possibly_hung` (a worker may still finish it), or its state file
     cannot be read. A dependency that will not complete for another
     reason it reports itself (its YAML does not parse, it is held by an
     invalid effort or the block list) holds the task here until that is
     fixed.
   - `depends_on_missing` — a task named in `depends_on` cannot complete:
     it has no task file in `todo/` and its state is not `completed`,
     `running` or `possibly_hung` (no state at all, or one left by a
     renamed or deleted task), so waiting will never release the task.
     `queue holds` names each such task and the ids it is missing; see "A
     task stays `deferred`". A task with both a missing and an unfinished
     dependency is counted here.
   - `depends_on_unmeetable` — a task named in `depends_on` exists but
     cannot complete: it is the task itself, it is in a dependency cycle
     with the task, or it is `failed_circuit_breaker`. `queue holds` names
     each such task and why for each dependency; see "A task stays
     `deferred`". A task with a missing dependency is counted under
     `depends_on_missing` first; one with an unmeetable and an unfinished
     dependency is counted here.
   - `deferred_cooldown` — a `deferred` state whose `next_eligible_at` has
     not passed, whoever wrote it: a pre-dispatch hook deferral or a
     deferral written by hand. See "A task stays `deferred`".
   - `input_hold`, `review_hold` — the pre-dispatch hook said the task is
     blocked on input files (exit 66), or not needed (exit 79). See "A task
     stays `deferred`" and "The pre-dispatch hook's exit codes".
   - `next_eligible_at_without_timezone` — a `deferred` state whose
     `next_eligible_at` has no timezone, as a hand edit such as
     `2099-01-01T00:00:00` does. It cannot be compared with the clock, so the
     task is held until the value is fixed. The supervisor logs an ERROR
     naming the state file once for each such value it reads, not every
     tick. Timestamps are UTC: write it with an offset, e.g.
     `2099-01-01T00:00:00+00:00`. Other tasks dispatch as usual.
   - `invalid_effort` — see "A task stays `deferred`".
   - A status name (`possibly_hung`, `running`, `failed_circuit_breaker`,
     `weekly_paused`, ...) — the task's state has that status, which is
     never dispatched.
   - `in_flight` — already running under this supervisor.
   - `unparseable_task`, `unparseable_state` — a task or state YAML that
     does not load; the supervisor log names the file.
5. No `no eligible tasks:` line since the last `dispatched task` line, on a
   supervisor that is ticking, means one of two things:
   - the ticks are not reaching candidate selection: every account is
     paused, throttled or without a reading, or every slot is taken;
   - there are eligible tasks, but no account will take any of them: each
     tick then logs `dispatch skipped task <id>: <reason>` per task, giving
     the account cap or session affinity that refused it.

   Look for `tick_dispatch failed` lines too.

## Cron / systemd watchdog not installed

**Symptom:** Supervisor died once (e.g., after a reboot) and didn't
come back.

**Steps:**
1. `claude-task-runner doctor` shows whether watchdog is installed.
2. `claude-task-runner install` auto-detects systemd vs cron, shows the
   proposed change, asks for confirmation. Accept it.
3. Verify. Under cron, `claude-task-runner watchdog queues` must print the
   queue, as its last line if it prints several: the watchdog manages only
   that one (see the next section if it does not). Stop the supervisor with
   `claude-task-runner supervisor stop`. The first tick after it exits
   restarts it, and `~/.claude_task_runner/watchdog.log` shows
   `verdict=restart`.

   Under systemd, `systemctl --user status claude-task-runner` shows the
   unit active. To test the restart, crash only the supervisor:

   ```sh
   systemctl --user kill --kill-whom=main --signal=KILL claude-task-runner
   ```

   On systemd older than 252, spell the option `--kill-who=main`, or run
   `kill -KILL <pid>` with the PID that
   `claude-task-runner supervisor status --queue <queue>` prints. After
   `RestartSec` (the queue's `[watchdog].restart_cooldown_s`, 30 s by
   default) the unit is active again with a new main PID, and
   `journalctl --user -u claude-task-runner` shows
   `Main process exited, code=killed, status=9/KILL`, then
   `Scheduled restart job`. In-flight `claude` workers keep running
   (`KillMode=process`). With `[supervisor].adopt_workers` on, the
   default, the new supervisor adopts them. A worker that finished
   while no supervisor ran is recorded from its log instead. The
   supervisor logs `recorded exited worker for task <id> from its log`,
   and the task gets that run's status, `completed` for a success.
   systemd also logs `Found left-over process` for each one still
   running, which is expected.

   Do not test with `kill <pid>` or `supervisor stop`. Both send SIGTERM,
   the supervisor exits 0, and `RestartPreventExitStatus=0` leaves it
   down, so `systemctl --user status` shows the unit `inactive (dead)`.
   A unit whose `ExecStop=` line has no leading `-` (see
   `systemctl --user cat claude-task-runner`) was installed before that
   prefix was added, and it shows `failed (Result: exit-code)` instead.
   Its ExecStop (`supervisor stop`, or `supervisor drain --no-wait` with
   adoption off) runs after the supervisor has gone and exits 1, and
   without the `-` systemd records that as a failure. Nothing crashed.
   Re-run `claude-task-runner install` to get the current unit. Start the
   supervisor again with `systemctl --user start claude-task-runner`. Do
   not drop `--kill-whom=main` either: the default, `all`, also SIGKILLs
   every in-flight `claude` worker in the unit's cgroup.

## A systemd `install` left the old supervisor running

**Symptom:** after `claude-task-runner install --queue <new>` under systemd,
`claude-task-runner supervisor status --queue <new>` shows no supervisor,
while `systemctl --user status claude-task-runner` shows the unit active with
a main process still running `supervisor start --queue <old>`. `install`
printed a note that the running unit keeps its supervisor, and
`systemd unit installed.` An older `install` printed
`systemd unit installed and started.` instead.

**Cause:** `install` rewrites the unit file, reloads systemd and runs
`systemctl --user enable --now claude-task-runner`. That starts a stopped
unit but does not restart a running one. systemd applies `ExecStart=`,
`WorkingDirectory=` and `Environment=` only when it starts the service, so
the running supervisor keeps its old queue and command until the unit
restarts. The restart policy (`RestartSec=`, `StartLimitBurst=`,
`StartLimitIntervalSec=`), `ExecStop=` and `TimeoutStopSec=` apply at the
reload, so a changed `[watchdog]` or `[task_caps].max_duration_s_per_task`
alone needs no restart, and `install` does not ask for one.

**Steps:**
1. To let the old queue's in-flight tasks finish first, drain its
   supervisor, then start the unit. A drained supervisor exits 0, which the
   unit does not restart.

   ```sh
   claude-task-runner supervisor drain --queue <old>
   systemctl --user start claude-task-runner
   ```

   `drain` returns once the supervisor has exited. Unless you pass
   `--timeout`, it waits as long as a task that started just before it
   may take: `[task_caps].max_duration_s_per_task`, both hook timeouts
   and one `[usage].poll_interval_s`, with no limit when the cap is 0.
   If it exits 4, the supervisor is still draining and the unit is still
   active, so `systemctl --user start` would do nothing. Run `drain` again
   before starting the unit.

2. Or switch at once:

   ```sh
   systemctl --user restart claude-task-runner
   ```

   With `[supervisor].adopt_workers` on, the default, the old queue's
   in-flight workers keep running, but no supervisor follows them until
   one runs for that queue again. That supervisor records each worker
   that finished in the meantime from its log.

## A systemd stop killed in-flight tasks (adoption off)

**Symptom:** with `[supervisor].adopt_workers = false`,
`systemctl --user stop` or `restart claude-task-runner` ends with
`State 'stop-sigterm' timed out. Killing.` and
`Main process exited, code=killed, status=9/KILL` in
`journalctl --user -u claude-task-runner`, and the tasks that were running
are dispatched again by the next supervisor.

**Cause:** with adoption off, the unit's `ExecStop` drains. The supervisor
dispatches nothing new and exits once its in-flight tasks finish. systemd
waits `TimeoutStopSec` for that, then SIGKILLs the supervisor. `install`
sets `TimeoutStopSec` to `[task_caps].max_duration_s_per_task`, the longest
a task may run, and to `infinity` when the cap is 0. A unit installed
before that change waits 14400 s whatever the cap. The timeout does not
cover a task whose `max_duration_s_override` is above the queue's cap, or
the time the pre- and post-dispatch hooks take.

**Steps:**
1. `systemctl --user show -p TimeoutStopUSec claude-task-runner` shows
   what the next stop waits.
2. After changing the cap, re-run `claude-task-runner install`. It rewrites
   the unit and reloads systemd, and the next stop waits the new timeout.
   The running supervisor needs no restart.
3. With a cap of 0, a stop waits until every in-flight task finishes. To
   end one sooner, kill only the supervisor; its tasks are dispatched again
   by the next one:

   ```sh
   systemctl --user kill --kill-whom=main --signal=KILL claude-task-runner
   ```

   With `[supervisor].adopt_workers` on, the default, a stop does not wait
   for tasks: the workers keep running and the next supervisor adopts them.

## Cron watchdog installed, but the supervisor stays down

**Symptom:** `crontab -l` shows the `# BEGIN claude_task_runner` block,
yet a stopped supervisor never comes back. Run in the queue directory,
`claude-task-runner doctor` warns under `watchdog_installed` that the
registry does not list the queue. With an empty registry, every tick in
`~/.claude_task_runner/watchdog.log` logs
`watchdog: no queues registered; nothing to do`. If the ticks log
`verdict=locked` instead, see
[Cron watchdog logs `verdict=locked`](#cron-watchdog-logs-verdictlocked).

**Cause:** a tick manages only the queue registered in
`~/.claude_task_runner/queues.json`. An older `install` did not register
its queue there, so the cron watchdog it installed has nothing to manage.

**Steps:**
1. `claude-task-runner watchdog queues` lists the registered queues. Here
   it prints nothing.
2. Register the queue:

   ```sh
   claude-task-runner watchdog register --queue <queue>
   ```

   Re-running `claude-task-runner install --queue <queue>` also works,
   because `install` now registers its queue.
3. The next tick, within a minute, starts the supervisor. `watchdog.log`
   shows `verdict=restart`, then `spawned supervisor`, and
   `claude-task-runner supervisor status` shows it alive.

## Cron watchdog logs `verdict=locked`

**Symptom:** the supervisor of the queue that the cron watchdog manages stays
down, and every tick in `~/.claude_task_runner/watchdog.log` logs
`verdict=locked detail='another supervisor (pid <pid>) holds global.lock;
starting none until it exits'`.

**Cause:** only one supervisor runs per user. Each one takes the per-user
`~/.claude_task_runner/global.lock`, and a second one exits with
`another supervisor is already running`. While another supervisor holds the
lock, a tick starts none, and counts no restart toward its crash-loop
backoff, so the managed queue's supervisor starts on the first tick after
that one exits. Usually the holder is the supervisor of the queue registered
before. `claude-task-runner install --queue <queue>` and
`claude-task-runner watchdog register --queue <queue>` replace the
registered queue, since the watchdog manages one, but they do not stop the
old queue's supervisor; both say so when they replace a queue whose
supervisor holds the lock. The holder can also be a supervisor started by
hand, or the systemd unit's.

**Steps:**
1. `ps -o args= -p <pid>` shows the holder's `--queue`.
2. To hand over now, drain it:

   ```sh
   claude-task-runner supervisor drain --queue <old-queue>
   ```

   It stops dispatching and exits once its in-flight tasks finish, and the
   next tick after that starts the managed queue's supervisor.
   `claude-task-runner supervisor stop --queue <old-queue>` exits sooner.
   With `[supervisor].adopt_workers` on, the default, the old queue's
   in-flight workers then keep running, but nothing reaps them until a
   supervisor runs for that queue again. That supervisor records each
   worker that finished in the meantime from its log.
3. If the holder is the systemd unit's supervisor, both the unit and the
   cron watchdog are installed. `claude-task-runner install uninstall`
   offers to remove each; keep the one you want.

## A registered queue was deleted or moved

**Symptom:** every minute, `~/.claude_task_runner/watchdog.log` gets a line
`watchdog: ERROR queue=<path> is not an existing directory, so its supervisor
was not restarted and the directory was not created`.
`claude-task-runner watchdog queues` prints a warning about the same path on
stderr. With the cron watchdog installed, `claude-task-runner doctor` warns
under `watchdog_installed` and prints the `unregister` command for the path.

**Cause:** the queue is registered with the cron watchdog (by `install` or
`watchdog register`), and its directory was later deleted, moved or replaced
by a file, or it sits on a filesystem that is not mounted. A tick skips that
path but keeps it registered, so a queue whose filesystem comes back is
managed again with no action. Before this was fixed, the tick recreated the
directory and started a supervisor on the empty queue. That supervisor held
the per-user `global.lock`, so the real queue's supervisor failed with
`another supervisor is already running`.

**Steps:**
1. `claude-task-runner watchdog queues` lists the registered queues and
   warns when the one the watchdog manages, the last, is not an existing
   directory.
2. If the queue moved, register the new path. It replaces the old one:

   ```sh
   claude-task-runner watchdog register --queue <new-path>
   ```

3. If it is gone for good, drop it:

   ```sh
   claude-task-runner watchdog unregister --queue <path>
   ```

   The directory need not exist. `unregister` prints `not registered:` and
   exits 0 when the queue is not listed. It exits 2 and leaves the file as
   it was when `queues.json` is corrupt: fix or remove the file, then
   register the queues you still want.
4. If its filesystem is not mounted, mount it. The next tick manages the
   queue again.
5. An older version may already have recreated the directory and started a
   supervisor on it, which still holds the lock. The real queue's
   `another supervisor is already running (...); pid=<pid>` error names that
   supervisor, and `ps -o args= -p <pid>` shows its `--queue`. If that is
   the recreated queue, unregister it first, since the next tick would
   otherwise restart it. Then stop it with
   `claude-task-runner supervisor stop --queue <path>`, and delete the
   directory once you have checked that it holds only an empty `todo/` and
   `.claude_task_runner/`.

## Cron watchdog logs that the queue's config does not load

**Symptom:** every minute, `~/.claude_task_runner/watchdog.log` has
`watchdog: ERROR queue=<queue> config=<toml> does not load, so its supervisor
was not checked or restarted:` followed by the error, and
`claude-task-runner watchdog tick` exits 1.

**Cause:** the managed queue's config fails to load. The TOML may not
parse, or it sets a value the schema rejects, or the config that
`install --config` or `watchdog register --config` recorded was moved or
deleted. A supervisor started with that file would fail to load it too, so
the tick leaves the supervisor alone, running or not. It does not fall
back to another config.

**Steps:**
1. The ERROR line names the file and the error.
2. Fix the file. Nothing needs re-running: the next tick loads it again.
   To check at once, run `claude-task-runner watchdog tick --dry-run`. It
   loads the same file, decides, starts nothing and saves no state, and it
   exits 0 once the file loads.
3. If a recorded config moved, record its new path:

   ```sh
   claude-task-runner watchdog register --queue <queue> --config <toml>
   ```

   Without `--config`, `register` drops the recorded config, and ticks go
   back to `<queue>/claude_runner.toml`. `register` refuses a config that
   does not load.

## Task worktrees filling the disk

**Symptom:** the repository's `.claude/worktrees/` holds hundreds of
directories and the disk is filling up. A queue whose pre-dispatch hook
creates one git worktree per task (ADR-0013) never removes them on its own.
On 2026-09-25 the nlmixr2lib queue had 305 of them, holding 36 GB.

**Steps (ADR-0034):**
1. Dry run. It fetches `<remote>/<parent_branch>` but removes nothing:

   ```sh
   claude-task-runner worktree reclaim --queue <queue>
   ```

   Each worktree whose task YAML names it gets one line: `would` (removable),
   `keep` with the condition it failed, or `FAIL`. The last line counts them.
2. Read the `keep` lines before applying:
   - `unmerged`: the branch is not in `origin/main` yet. Consolidate it
     first (`/runner-merge-claude-branches`).
   - `dirty`: uncommitted work. Look at it by hand; the reclaim never
     discards it.
   - `status`: the task is not `completed`. A sidecar, resume or retry
     still needs the directory.
   - `in_flight`: a dispatch thread still holds the task; try again later.
   - `unpushed`: an `agy` workspace clone holds a commit no remote ref
     has. Push it as the clone's user, or look at it there.
   - `not_a_clone`: a recorded workspace is not where `workspace_template`
     puts the task's, or not a clone an `agy` account's user owns (see
     "Adding an `agy` account", step 6); remove it by hand.
   - `partial`: a workspace with no `.git`, what a removal cut short leaves.
     The command exits 1 while one is there; remove it by hand.
3. Apply, optionally in batches:

   ```sh
   claude-task-runner worktree reclaim --queue <queue> --apply --limit 50
   ```

   The command exits 1 when a fetch, a probe or a removal failed, and 2 when
   it could not run at all. A summary ending in `branch(es) kept by git
   branch -d` means the worktree is gone but git refused to delete a local
   branch that is not merged into its upstream. Check it with
   `git branch -vv`; the reclaim never uses `-D`.
4. To keep the count bounded from now on, add this to
   `<queue>/claude_runner.toml` and send the supervisor SIGHUP (it re-reads
   the file on its next tick) or restart it:

   ```toml
   [worktree_reclaim]
   periodic  = true
   lock_file = ".run/setup_worktree.lock"   # the flock the pre-dispatch hook takes
   ```

   Each pass removes at most `max_per_pass` worktrees, so clear a large
   backlog with the CLI first. A pass runs every `interval_s` (an hour by
   default); the supervisor checks it once a tick, so the settings refuse
   an `interval_s` under `[usage].poll_interval_s`. Task YAMLs are read from `todo/` and `done/`
   (`[worktree_reclaim].task_dirs`). A task whose YAML has moved anywhere else
   is invisible to the runner: add that directory to `task_dirs`, or remove
   its worktree by hand.
