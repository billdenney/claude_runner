# ADR-0005: Try `claude --resume`, fall back to fresh restart

- **Date:** 2026-05-03
- **Status:** accepted

## Context

When the 5-hour window resets mid-task, the in-flight task either
(a) keeps running (we let it finish naturally, which works because we
throttle pre-emptively at 90%), or (b) failed at the rate-limit boundary
and needs to be re-dispatched in the new window.

Option (b) wastes tokens if we re-prompt from scratch — the cache is cold
and the model has to re-read the entire paper / source files.
`claude --resume <session_id>` reuses the prior conversation state.

## Decision

`runner.session.plan_next_spawn(task, state, *, settings, …)` returns a
`SpawnPlan` (`strategy` ∈ `{RESUME, FRESH}`):

> **Amended (2026-06-13):** the entry point was named `resume_or_fresh(task)`
> in this ADR's original draft. It now lives at
> `runner.session.plan_next_spawn` and takes the `Task` plus its `TaskState`
> (session id and attempt counters live on the state, not the task) and a
> `SessionSettings` slice, returning a `SpawnPlan`. The decision logic below
> is unchanged in substance.

1. If `state.session_id` is set and the session JSONL file exists at
   `~/.claude/projects/<proj>/<session_id>.jsonl`:
   - Spawn `claude --resume <session_id> --print "Continue where you left off."`
   - If process exits with a `--resume`-specific error within
     `session.resume_fail_fast_s` seconds, fall through.
2. Fresh: spawn with original prompt; capture new session_id; update the
   task's state.

`state.resume_attempts` is incremented per try and capped at
`[session].max_resume_attempts` (default 3). Beyond cap, only fresh restarts
are attempted.

## Alternatives considered

- **Always fresh restart:** wastes cache; slower; more expensive.
- **Always resume (no fallback):** fails when session JSONL is missing
  (e.g., disk cleanup, machine swap) — task gets stuck.

## Consequences

- (+) Cheapest cross-window continuation when sessions are healthy.
- (+) Robust to session-file loss.
- (-) Slightly more code than a single strategy. Worth it for the cost
  savings and reliability.

## Reversibility

High. Setting `max_resume_attempts = 0` makes the system always-fresh.

## Update (2026-09-25)

The fast fall-through in step 1 was never built. The dispatcher runs one
`claude --resume` per attempt and never turns a failed resume into a
fresh spawn within that attempt. Every resume attempt, successful or
not, increments `resume_attempts`. Once the count reaches
`[session].max_resume_attempts`, `runner.session.plan_next_spawn` plans a
fresh dispatch, and a resume whose session JSONL is missing goes fresh
at once. `[session].resume_fail_fast_s` existed only for the unbuilt
step, and it has been removed, along with the never-called
`fall_through_to_fresh`. The loader rejects a queue TOML that still sets
the key, with a message saying to delete it. `tests/integration/test_dispatcher.py`
(`TestResumeAttemptCounting`) pins the behaviour described here.

## Update (2026-12-12)

The session JSONL is looked up under the `CLAUDE_CONFIG_DIR` of the account
the attempt is dispatched through (`<config_dir>/projects/<proj>/<session_id>.jsonl`,
`~/.claude` when the account's `config_dir` is empty), as ADR-0024 says a
session is namespaced. The first step above names only `~/.claude`, and the
code did the same: `runner.session.plan_next_spawn` took no account, so a
task on an account with a non-default `config_dir` found no session and
planned a fresh dispatch every time, and one whose session sat in
`~/.claude` would have planned a resume that `claude --resume` could not
honour. `plan_next_spawn` now takes the account's `config_dir` (or the
`projects` folder itself) and has no default for either, so a caller cannot
leave the account out. A `config_dir` that cannot be expanded finds no
session; the dispatch then refuses that directory with its own reason.
`tests/unit/test_resume_account_dir.py` pins both entry points that plan a
spawn.

For an account that runs as another Linux user (`linux_user`), dispatch pins the
worker's `HOME` (`sudo -n -u <user> env HOME=<that user's home> ...`) instead of leaving
it to `sudo`'s `env_reset`, so where the worker keeps its sessions is where the planner and
every reader of the account's state look (`config.paths.effective_config_dir` with the
account's `linux_user`), whatever the sudoers policy keeps of the caller's environment.
**The TTY usage capture is refused for such an account.** It starts `claude` as the
supervisor, so it would report the supervisor's own usage under the account's name (an
empty `config_dir`) or write the other user's directory as the supervisor (a set one), and
running it through `sudo` is not supported. `[usage].source = "tty"` and `"api_then_tty"`
are therefore refused when the settings load for an account whose `linux_user` is another
user, the doctor's `usage_capture_accounts` check fails it for settings that got here
another way, the TTY source cannot be built for one, and `capture()` raises a spawn error
for it, which every `usage` subcommand that captures (`render`, `json`, `healthcheck`,
`capture`, `whoami` without `--quick`, `refresh`) reports. `[usage].source = "api"` reads
that user's own token and has neither problem. `tests/unit/test_capture_refusal.py` pins it.
