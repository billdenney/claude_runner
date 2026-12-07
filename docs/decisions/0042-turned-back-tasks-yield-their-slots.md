# ADR-0042: Tasks the pre-dispatch hook turns back no longer starve ready work

- **Date:** 2026-12-07
- **Status:** accepted
- **Related:** ADR-0013 (pre/post-dispatch hooks), ADR-0014 (every cutoff is a
  setting), ADR-0026 (exit 1 parks a task `deferred`), ADR-0029 (the block
  list, and freeing a deferral's slot), ADR-0030 (readiness gates: the
  selector's per-tick, no-dispatch checks), ADR-0036 (a loud selector park)

## Context

The pre-dispatch hook's only way to say "not now" was exit 1 (ADR-0026). The
runner parked the task `deferred` with `next_eligible_at = now +
[failure_classifier].deferral_recheck_cooldown_s` (900 s) and tried it again
after that, running the hook again. On the nlmixr2lib queue the hook used
exit 1 for three different things:

- an input file missing or bad, with a row open in its acquisition register
  (31 tasks; `oasweep_PMC11015073` had `deferral_count` 875);
- the paper already extracted, found by its duplicate check (4 tasks;
  `oasweep_PMC12706408` had 611);
- a genuinely temporary wait, such as a trim the trim daemon has not
  produced yet.

Eligible tasks were sorted by (priority rank, task id), and a dispatch takes
its slot when its thread starts; the hook runs inside the thread, so a task
it turned back held a slot until the next tick reaped it. With 2 free slots,
60 s ticks and 35 turned-back tasks that sorted first, one pass over them
took about 18 minutes, longer than the 15-minute cooldown, so the first of
them were eligible again before the pass reached anything else. The 168
never-tried tasks behind them (`oasweep_PMC9131426` onward) never got a
slot: from 05:20 to 10:11 UTC on 2026-12-07 the personal account made 333
dispatches over 38 distinct tasks, nearly all turned back about 14 times
each.

## Decision

### The hook's exit-code contract

| exit | meaning | stdout must carry | the runner |
|---|---|---|---|
| 0 | ready | nothing | starts the worker |
| 1 | wait a while | nothing | parks `deferred`, retries after a cooldown that doubles per exit 1 in a row |
| 66 | blocked on input files | one `BLOCKED_ON: <absolute path>` line per file | parks `deferred` on an **input hold** |
| 79 | not needed | one or more `NOT_NEEDED: <reason>` lines | parks `deferred` on a **review hold** |
| other, or a timeout | hard failure | | records a failed run, counted toward the circuit breaker (unchanged) |

- The marker lines go to **stdout**, which hooks otherwise leave free; the
  human-readable message stays on stderr and becomes the hold's reason (for
  66) as before. A marker line is the prefix, exactly as written (upper
  case, one space after the colon), at the start of a line; other stdout
  lines are ignored. Paths must be absolute; each is normalised with
  `os.path.normpath` (lexically, so `/q/./a` and `/q/x/../a` are `/q/a`)
  and counted once; the `NOT_NEEDED:` texts are joined with `; `.
- **A 66 or 79 without its lines breaks the contract and fails loud**: a
  66 with no `BLOCKED_ON:` line, with a relative or empty path, with a path
  that ends in whitespace (kept, the hold would wait for a file of that
  name and never end), or with a line that starts `BLOCKED_ON:` but not
  `BLOCKED_ON: `; a 79 with no
  non-empty `NOT_NEEDED:` text. It is recorded as a hard failure (counted
  toward the breaker like any other) whose error says what was missing,
  and logged as an ERROR. A hook therefore cannot park a task on a hold by
  accident: a stray 66 or 79 from a tool the hook runs under `set -e`
  carries no marker lines.
- Marker lines that come with another exit code are ignored, with a WARNING
  naming the code they belong to.
- 66 is `sysexits.h`'s `EX_NOINPUT` ("an input file did not exist or was
  not readable"), the meaning wanted here. 79 is the first code above the
  `sysexits.h` block (64-78), so it inherits no meaning. Neither is a code
  the shell (1, 2, 126-165, 255) or git (1, 128, 129) exits with, nor one
  the nlmixr2lib hook or the scripts it runs produce. 1 keeps its meaning.
  The codes are protocol constants in `runner.hooks`, not settings: a
  queue's hook and the runner must agree on them, and a per-queue value
  would let them disagree.

### Input hold (exit 66)

The dispatcher records a `TaskHold(kind="input")` on the state with an
`InputFingerprint` per named path: absent, or present with `size`,
`mtime_ns` and the SHA-256 of its contents. A file that exists but cannot
be read is recorded without a hash, with the error; one whose stat fails
for a reason other than a missing file is recorded as not existing, with
the error. `deferred_reason` starts `input hold: waiting for a change to
<paths>: <hook stderr>`; there is no `next_eligible_at`.

The selector checks held tasks before its other gates, without running the
hook or taking a slot, under the per-tick cost contract of ADR-0030: one
`stat` per named file. Only when a file's size or modification time differs
from the recorded one does it hash the file; a different hash, a file that
appeared or disappeared, or a stat error that changed, releases the hold:
the task goes back to `pending` (the hold and the reason cleared) and is
admitted in the same pass, and an INFO line names what changed. A file
whose stat moved but whose bytes did not (a `touch`) keeps the hold, and the
new stat is written so the next tick does not hash it again. A file that
could not be read releases the hold as soon as its stat moves, since
nothing else can tell. This is what covers a bad stub: a paywall page saved
as the PDF is present, so a test for existence (a `requires` element) would
pass it; replacing it with the real paper changes its size, time and hash.

The files are fingerprinted after the hook has exited, so a file that
arrives or changes between the hook's look at it and the fingerprint would
be recorded as the file the hook judged, and the hold would wait for a
change that has already happened. The dispatcher closes that window: it
notes the wall-clock time the hook started, and a file whose ctime (set by
the kernel on every write, rename into place or `touch`, and not settable
by a caller) is at or after that time, less a one-second slack for the
kernel's coarse timestamps (`holds.CTIME_SLACK_NS`), or whose stat moves
while it is hashed, is recorded with `changed_while_hook_ran`. The next
check releases such a hold at once ("changed while the hook ran"), so the
hook judges the file again; a file just placed before the hook costs at
most that one extra run. What is left open is a filesystem whose ctimes do
not follow the local clock (a network filesystem whose server clock is
more than the slack behind) or that does not update ctime on a rename;
there, and for any hold that should have ended, `claude-task-runner queue
release <task_id>` releases it. A hook must not write the files it names:
each would be marked and released at every check, which only the refill
cap would bound.

The queue's hook stays responsible for its own acquisition register: the
runner never reads or writes `needs_acquisition.jsonl` for this. A register
row closed without its file changing (marked resolved by hand) leaves the
hold in place until `claude-task-runner queue release <task_id>`.

### Review hold (exit 79)

The dispatcher records a `TaskHold(kind="review")` with the hook's
`NOT_NEEDED:` reason; `deferred_reason` starts `review hold:` and says how
to release it. The selector never releases it. The operator reviews the
task and either removes its YAML from `todo/` or runs `claude-task-runner
queue release <task_id>`, which puts it back to `pending` (it releases an
input hold the same way). Auto-closing such tasks was considered and
rejected by the operator in favour of a hold for review.

### Back-off on exit 1

The n-th exit 1 in a row waits `deferral_recheck_cooldown_s * 2^(n-1)`,
capped at the new `[failure_classifier].deferral_recheck_max_cooldown_s`.
Left out, the cap is one day (86400 s), or the base cooldown when that is
longer; set, it must be at least the base (the settings refuse a cap set
below it), and a cap equal to the base turns the back-off off. With the
defaults: 15 min, 30 min,
1 h, 2 h, 4 h, 8 h, 16 h, then a day. The count is a new state field,
`consecutive_hook_deferrals`, which the `running` write resets to 0 when a
worker starts. `deferral_count` keeps its meaning (every deferral in a row
since the task last dispatched, holds and unstartable workers included,
also reset by the `running` write). A worker that could not be started
(`worker_start_deferred`) keeps the flat cooldown: its cause is the
operator's to fix, and a back-off would only delay the task after the fix.

### Dispatch order

Every view of the order, the supervisor's tick, `planned_dispatch_order`,
`preview_selection` (`queue holds`) and `queue list --order-by-dispatch`,
sorts by `dispatch_sort_key`:

1. priority rank (high, normal, low);
2. tasks the hook has not turned back since a worker last started for them
   (which includes every task never tried) before tasks it has;
3. among the turned-back, least recently turned back first;
4. task id.

Every turn-back (exit 1, 66 or 79) stamps `last_turned_back_at`; the
`running` write clears it. `dispatch_sort_key` replaces `priority_sort_key`;
`queue list --order-by-dispatch --json` gives each row's key as `[rank,
turned back (0 or 1), last turned back at or null, id]`.

### Immediate refill

A dispatch thread whose dispatch the hook turned back tells the supervisor
(`runner.turn_backs.TurnBackLog`). The sleep between ticks wakes for it and
runs a refill pass (`daemon.run_refill_pass`): it waits for the turned-back
threads to end, then reaps, selects and dispatches as a tick's dispatch step
does, on the account states of the last tick, and saves the snapshot. It
reads no usage: the pass only reuses slots the last tick's decisions already
allowed, and each account's cap and throttle target still bound it. The
sleep then continues to the time it was first due, so the next tick keeps
its time.

The guard against spinning: a pass runs only after a turn-back since the
last pass; at most `[dispatch].refill_passes_per_tick` passes (default 5,
`0` turns refills off) run between two ticks, with one WARNING when a
tick's passes run out; none runs during a stop, a drain or a signal's
wake; a pass that raises is logged and ends the passes until the next tick;
and each dispatch step first takes the requests made before it, so a
request left when the passes ran out is answered by the next tick instead
of spending one of its passes. A queue whose every candidate is turned back
therefore costs at most `refill_passes_per_tick` extra passes a tick, and
fewer as its candidates run out: each turn-back parks its task with a
cooldown of at least two ticks or a hold.

The default of 5 is a cost trade-off: a pass on a queue of 7,000 tasks
takes several seconds to select, and five of them fit in a 60 s tick.

### What the operator sees

- `queue holds` counts the new categories `input_hold` and `review_hold`,
  and `--json` lists `input_holds` (each with its files) and `review_holds`
  (each with the hook's reason).
- `supervisor.json` (schema v10; a v9 file loads unchanged) keeps the last
  50 dispatches with whether the hook turned each back
  (`recent_dispatches`), across restarts. `/runner-status` prints how many
  of them were turned back, and words the two holds: a review hold under
  "Not normal right now", an input hold under "For your information".
- The supervisor log has a line per turn-back (a WARNING for a review
  hold, INFO otherwise) and an INFO line per release.

### Reused, not rebuilt

- The `deferred` status with a reason prefix, as the readiness (ADR-0030),
  effort (ADR-0010) and dependency (ADR-0036) gates park; the selector's
  other gates recognise only their own prefixes, so they neither clear nor
  overwrite a hook hold, and `_park_deferred` clears a hold when a gate
  replaces it.
- The selector's per-tick, no-dispatch check of ADR-0030, and its
  `read_only` mode, so `queue holds` previews a release without writing.
- `deferral_recheck_cooldown_s` as the back-off's base, and the existing
  `deferral_count`.
- `sleep_until_woken`'s sliced sleep, which already ends early for a stop
  or a drain, for the refill wake.
- The `queue restart-fresh` pattern for `queue release` (a state rewrite
  refused, with exit 1 and the reason, when it does not apply).

## Alternatives considered

- **Have the hook write a `requires:` element into the task YAML.** The
  selector's file gate checks existence only, so it cannot see a bad stub,
  and a task YAML is the operator's file, which the runner does not edit.
- **A new task status (`held`).** Every consumer of `TaskStatus` (the CLI,
  `/runner-status`, reconciliation, the counts) would have to learn it;
  `deferred` with a prefix and a structured `hold` is the pattern those
  consumers already handle.
- **Close duplicates automatically.** The operator chose a hold for review:
  the duplicate check can be wrong, and a closed task leaves no trace in the
  queue.
- **Refill with a whole early tick.** A tick reads usage; one extra reading
  per turn-back is API calls and, in TTY mode, a pseudo-terminal capture,
  for nothing the last reading did not already say.
- **Only reorder, without refills or holds.** The reordering alone gets the
  ready task in the regression test dispatched at tick 18 instead of never,
  but the 31 blocked tasks would still be re-dispatched every cooldown.

## Consequences

- A task blocked on an input file costs one hook run per change of that
  file, instead of one every 15 minutes; a duplicate costs one hook run in
  all. Only genuinely temporary waits keep re-running the hook, at a
  cadence that slows to once a day.
- The regression gate (`tests/integration/test_turned_back_starvation.py`)
  drives the supervisor's tick and sleep on a fake clock with a real hook:
  35 turned-back tasks sorting before one ready task, 2 slots. The ready
  task dispatches at tick 3 with the defaults and at tick 18 with refills
  off; before this decision it never did. A hold released before every
  selection is held to six dispatches a tick.
- **Compatibility of the settings:** a queue TOML that sets
  `deferral_recheck_cooldown_s` above a day and no cap keeps loading: the
  cap left out follows the cooldown up, so its exit 1 waits the cooldown
  every time, as before. Only a cap set explicitly below the cooldown is
  refused.
- **Deploy:** the queue's hook keeps working unchanged (its exit 1 now
  backs off). To use the holds, change the hook as below after the runner
  is deployed: a hook that exits 66 or 79 for an older runner records a
  hard failure, counted toward the breaker.
- **Rollback:** state files this runner writes carry three new keys
  (`consecutive_hook_deferrals`, `last_turned_back_at`, `hold`), and
  `supervisor.json` is schema v10. An older runner refuses both (every
  model forbids unknown keys), and its startup quarantine (ADR-0028) would
  move the state files aside. Roll forward instead, or strip the three keys
  and `recent_dispatches` (and set `schema_version` back to 9) first.

## Reversibility

Medium. The exit codes are a contract with each queue's hook; the order,
the back-off (cap equal to the base) and the refills (`0`) can each be
turned back to the old behaviour by setting alone.

## Queue hook change (nlmixr2lib_ingestion)

Of `_scripts/hooks/setup_worktree.sh`'s `exit 1` sites:

- **Step 1.6, the acquisition gate** (an open register row names an input,
  missing or bad): becomes **exit 66**, naming the input the gate reported
  (all the task's inputs if its message does not parse as one).
- **Step 1.7, the duplicate check** (already extracted): becomes
  **exit 79**, with the check's message as the reason.
- **Step 1.5, the task's own `block_dispatch` row**: stays exit 1. The
  selector already skips such a task through `[dispatch].dispatch_block_file`
  (ADR-0029); the hook sees it only when a row lands between selection and
  dispatch, and it names no file.
- **Step 2, the trim backstop** (`<stem>_trimmed.md` not produced yet, for a
  task without `requires:`): stays exit 1, a temporary wait; the same run
  stamps `requires:`, so from the next tick the selector's readiness gate
  holds the task without a dispatch (ADR-0030).

Its stale hint that a deferral "counts toward
failure_circuit_breaker_threshold" (untrue since ADR-0026) is reworded.

```diff
--- a/_scripts/hooks/setup_worktree.sh
+++ b/_scripts/hooks/setup_worktree.sh
@@ -20,12 +20,21 @@
 #   $ATTEMPT            — attempt number
 #   $SESSION_ID         — claude session id on resume; empty on fresh
 #
-# Exit codes:
-#   0 — readiness OK and worktree ready; dispatch proceeds.
-#   1 — task is deferred (input not yet trimmed/errata-checked, or other
-#       transient issue). Caller (the supervisor) re-attempts on its
-#       retry schedule.
-#   non-1 non-zero — hard failure (config bug, git error); needs operator.
+# Exit codes (claude_task_runner ADR-0026, ADR-0042):
+#   0  — readiness OK and worktree ready; dispatch proceeds.
+#   1  — wait a while (a trim not produced yet, a block_dispatch row the
+#        selector has not seen yet). The runner tries again after a
+#        cooldown that doubles with each exit 1 in a row.
+#   66 — blocked on input files: each printed on STDOUT as
+#        "BLOCKED_ON: <absolute path>". The runner holds the task, without
+#        running this hook again, until one of them appears, changes or
+#        disappears (or `claude-task-runner queue release <id>`).
+#   79 — not needed (already extracted): the reason printed on STDOUT as
+#        "NOT_NEEDED: <reason>". The runner holds the task for review until
+#        `claude-task-runner queue release <id>`.
+#   other non-zero — hard failure (config bug, git error); needs operator.
+#   A 66 without a BLOCKED_ON line, or a 79 without a NOT_NEEDED line, is a
+#   hard failure too. Human-readable messages go to STDERR as before.
 set -euo pipefail

 QUEUE_DIR="/home/bill/gitlab/nlmixr2lib_ingestion"
@@ -101,7 +110,20 @@
                --needs-file "$NEEDS_ACQUISITION_FILE" --queue-dir "$QUEUE_DIR")" || acq_rc=$?
   if (( acq_rc == 1 )); then
     echo "DEFERRED: $TASK_ID — ${acq_msg}" >&2
-    exit 1
+    # acquisition_gate.py prints "input awaits re-acquisition: <path> (<why>)".
+    # Name that input; if the message does not parse as one of this task's
+    # inputs, name every input, so the hold still clears when the file is
+    # replaced.
+    blocked="${acq_msg#input awaits re-acquisition: }"
+    blocked="${blocked%% (*}"
+    named=""
+    for src in $TASK_INPUTS; do
+      if [[ "$src" == "$blocked" ]]; then named="$src"; fi
+    done
+    for src in ${named:-$TASK_INPUTS}; do
+      echo "BLOCKED_ON: $src"
+    done
+    exit 66
   elif (( acq_rc != 0 )); then
     echo "ERROR: $TASK_ID — acquisition gate failed (exit ${acq_rc}); see the message above" >&2
     exit 2
@@ -129,7 +151,9 @@
 # -----------------------------------------------------------------------
 if dedup_msg="$(python3 "${QUEUE_DIR}/_scripts/dedup_check.py" "$TASK_ID" 2>&1 >/dev/null)"; then
   echo "DEFERRED: $TASK_ID — ${dedup_msg:-already extracted (duplicate)}" >&2
-  exit 1
+  # Not needed: held for the operator's review, never re-checked on its own.
+  echo "NOT_NEEDED: $(printf '%s' "${dedup_msg:-already extracted (duplicate)}" | tr '\n' ' ')"
+  exit 79
 fi

 # -----------------------------------------------------------------------
@@ -177,7 +201,7 @@
       if ! systemctl --user is-active --quiet nlmixr2lib-trim-daemon.service 2>/dev/null; then
         echo "  Hint: nlmixr2lib-trim-daemon.service is not active — restart with" >&2
         echo "        systemctl --user start nlmixr2lib-trim-daemon.service" >&2
-        echo "        This defer counts toward failure_circuit_breaker_threshold." >&2
+        echo "        Until it runs, this task is retried with a doubling cooldown." >&2
       fi
       exit 1
     fi
```
