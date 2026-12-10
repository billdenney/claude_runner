# ADR-0043: The runner takes the queue's register lock to append to the block-list

- **Date:** 2026-12-10
- **Status:** accepted
- **Related:** ADR-0029 (the block-list the selector reads), ADR-0033 (the
  terminal-close gate, the runner's only writer to it; this ADR changes how it
  appends, and leaves its row and its rules unchanged)

## Context

`[dispatch].dispatch_block_file` names a JSONL file in the queue, the
register of the queue's own tooling (for the nlmixr2lib queue,
`needs_acquisition.jsonl`). The file is the queue's: its scripts add rows,
close them and rewrite the whole file. The runner reads it every tick
(`blocked_task_ids`) and, since ADR-0033, appends one row to it when a run
closes on a terminal disposition (`ensure_terminal_gate`).

The queue's scripts rewrite the file under an advisory lock, an `flock` on
`<register>.lock`: they read the rows, change them and `os.replace` a temp
file over the register. The runner appended with a bare `open(..., "a")`, so an
append that landed between a rewrite's read and its replace was lost without
a trace: the replace wrote the rows the rewrite had read and nothing else.
The task whose row was lost was dispatched again. The window is narrow, and
nothing detected a loss.

The runner must not import the queue's scripts, so the lock convention has to
be written down where both sides can honour it.

## Decision

### The protocol

Every writer to a register that a runner reads as its block-list, the runner
included, follows this. `block_list.append_block_row` is the runner's side.

1. **The lock file** is the register's path plus `.lock`, beside it
   (`needs_acquisition.jsonl.lock`). It is created when missing, never
   deleted and never replaced: a lock on a file that has been replaced locks
   nothing.
2. **The lock** is an exclusive `flock(2)` (`fcntl.flock(fd, LOCK_EX)`, or
   `flock(1)`) on a file the taker opens itself. A taker waits for a holder
   a bounded time, 30 s in the runner (`BLOCK_LOCK_WAIT_S`) and in the
   queue's `acquisition_register.py`, retrying a non-blocking lock every
   0.05 s, and then fails with an error that names the lock file. **It never
   goes on without the lock.**
3. **A holder keeps the lock for one append, or for a rewrite from its
   re-read to its replace**, and for nothing slower: every other writer
   waits behind it.
4. **A rewrite re-reads the register inside the lock** and replaces it with a
   temp file in the same directory and `os.replace`, never by truncating it
   in place. A reader that takes no lock then sees the file before the
   rewrite or after it, never part of each.
5. **An append is whole lines**, each ending in `\n`, written in one call. The
   runner also puts a `\n` first when the register's last byte is not one (a
   hand edit), so the new row is a line of its own: a queue reader refuses two
   rows run together on one line.

The runner's helper is `claude_task_runner.filelock.flock_exclusive`
(exclusive `flock`, bounded wait, `LockTimeout`), the loop the worktree
reclaim already used for the pre-dispatch hook's lock, moved to a module of
its own so that the two share it.

### What the runner reads, and what it writes

The runner has one reader of the register and one writer.

- **`blocked_task_ids`** (the selector's per-tick read, and the terminal gate's
  check for an existing row) takes **no lock**. It tolerates what a lock-free
  read can see: rule 4 makes a rewrite atomic to it, and a row being appended
  may show as a part-written last line. A part-written object is never valid
  JSON, so that line blocks nothing, with the existing once-per-text WARNING,
  and the next read, a tick later, sees the whole row. A task whose row is
  being appended is dispatched in that one tick at worst, which the
  pre-dispatch hook's own check of the register still catches.
- **`append_block_row`** (called by `ensure_terminal_gate`) takes the lock as
  above. On `LockTimeout`, or any other `OSError`, nothing is written; the
  terminal gate logs a WARNING that names the lock file and leaves the task
  ungated, as it does for every write failure (ADR-0033: a register problem
  must not fail a run that succeeded). The failure is now visible, where a
  lost row was not. A write that fails part-way, on a full disk for example,
  can leave a cut-off last line; the newline that the next append puts first
  keeps the next row on a line of its own. The runner's reader warns about the
  cut-off line, as for any line that is not JSON; a strict reader, such as the
  queue's, refuses it until someone repairs it.
- **`already_gated`**, the check for an existing row before the append, runs
  without the lock, so two gates for one task that run at the same moment can
  each append a row. The second row is a duplicate with the same effect, which
  is harmless; the lock keeps rows from being lost, not from being repeated.

No other runner code opens a register file.

### `task_id` is read as `task`

The queue's gate treats a row with `block_dispatch` true and the task's id in
`task` **or** `task_id` as a block (`acquisition_gate.blocks_task`); its
local-LLM screen writes `task_id`. `blocked_task_ids` read only `task`, so the
selector dispatched a task the queue's gate blocked. It now reads both keys,
and a row with both blocks both ids. The runner still writes `task`.

## Alternatives considered

- **Keep the lock-free append and detect a loss.** A row that went missing
  cannot be told from a row that was never written, and a re-dispatch costs a
  full-effort run.
- **Lock the register file itself.** A rewrite replaces the file, so the
  lock would be on a file no one else holds after the replace. A sidecar lock
  file survives it.
- **Take a shared lock for reads.** A read of the register on every tick would
  wait behind every rewrite, and buys nothing, since a read is already safe
  against both writers (rule 4 and the torn-line rule above).
- **Fall back to an unlocked append after the wait.** That is the lost row
  again, now rarer and still silent.
- **Import the queue's `acquisition_register.py`.** The runner serves queues
  that have no such script; the convention is the interface, not the module.

## Consequences

The nlmixr2lib queue's `_scripts/acquisition_register.py` follows rules 1 to 4
(checked 2026-12-10: `<register>.lock`, `LOCK_EX | LOCK_NB` polled every 0.05 s
for 30 s, `update_rows` and `replace_contents` re-reading and replacing under
it). A queue that rewrites its register without the lock gets no protection
from the runner taking it.

The terminal gate may wait up to 30 s in `_finalize_state` for a rewrite that
holds the lock; a holder keeps it well under a second. The wait is a
parameter of `append_block_row` if a queue needs another bound.

The lock file `<register>.lock` is created in the queue directory the first
time the runner appends. It belongs in the queue's `.gitignore` if the queue
is a repository.

## Reversibility

Replacing `append_block_row` by the bare append restores the earlier
behaviour exactly. The row format and the register are unchanged, and a
register written under the lock reads the same without it.
