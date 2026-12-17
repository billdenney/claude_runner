# First-time queue setup

Walks an operator from an empty directory to a running supervisor draining
its first task. Replaces the absent `claude-task-runner config init`
subcommand referenced in older docs (see ADR-0017).

## 1. Install the package

```sh
pip install -e '/path/to/claude_task_runner[dev]' \
  -c /path/to/claude_task_runner/.github/ci-constraints.txt
which claude-task-runner   # verify on PATH
```

The `dev` extras add the test and lint tools (`pytest`, `ruff`, `mypy`,
`pre-commit`). The runner and the doctor need none of them. The
constraints file holds mypy and types-PyYAML at the versions CI uses.

Then install the skills:

```sh
claude-task-runner install-skills --yes
```

A worker reads skills from the `skills/` directory of its own account's
`CLAUDE_CONFIG_DIR` and from nowhere else. So this installs into the default
`~/.claude/skills/`, where an interactive session reads the operator skills,
and into the `skills/` of every account in the queue's settings (`--queue`,
default the current directory; `--config` names the settings file). An
account on a custom `config_dir` (for example `~/.claude_personal`) gets its
own copy; two accounts that share a directory get one. With no
`claude_runner.toml` in the current directory only `~/.claude/skills/` is
installed, so run it in the queue directory once the TOML names the accounts,
and again whenever you add an account or a skill.

It installs two kinds of skill (symlinked by default, so edits to the
source tree flow through):

- **Operator skills** (`runner-status`, `runner-usage`, `runner-add-task`,
  `runner-answer-sidecar`, `runner-merge-claude-branches`) — invoked by you
  from an interactive `claude` session.
- **Agent skills** (`agent-stop-and-ask`, `agent-bash-patterns`) — consulted
  by the *dispatched worker*, not by you. A worker's prompt is just
  `task.prompt` with no skill injection, so a worker discovers skills the
  same way any `claude` session does: from its config directory's `skills/`.
  They no-op in interactive use, so installing them in every directory is
  harmless.

`claude-task-runner doctor` reports any skills that aren't installed, in each of those directories.

## 2. Create the queue directory

```sh
mkdir -p /path/to/my_queue/todo
cd /path/to/my_queue
```

This directory becomes the queue's root. Tasks live under `todo/<id>.yaml`;
state lives under `.claude_task_runner/` (auto-created on first dispatch).
Create the directory first. A command that reads or writes the queue, such
as `queue add`, `queue list` or `supervisor start`, exits 2 with
`--queue is not an existing directory` rather than create a queue from a
mistyped or deleted path, or report it empty. `doctor` fails its
`queue_layout` check instead.

## 3. Write a minimal `claude_runner.toml`

A queue inherits every default from
`src/claude_task_runner/config/defaults/settings.toml`. The TOML at
`./claude_runner.toml` only needs to **override** what's queue-specific.
Settings are merged section-by-section; the schema is strict
(`extra="forbid"`), so any typo is flagged at load time. Numbers must be
finite: a setting of `inf` or `nan` fails to load, and so does a duration
longer than ten years. Where a setting has an "unlimited" value, it is `0`,
as the defaults file's comments say. A `[dispatch_pct].timezone` must be a
name this system's time zone database has, such as `America/New_York`, or
empty for the system's local time.

A working minimum:

```toml
# claude_runner.toml — minimal queue config

[claude]
# config_dir = ""   # CLAUDE_CONFIG_DIR override. Empty (default) = ~/.claude.
                    # Set to e.g. "/home/bill/.claude_personal" if `claude
                    # /login` for the dispatching account was run under a
                    # non-default config dir. The runner's `/usage` capture
                    # also reads from this dir, so the throttle math is
                    # measured against the correct account's quota.

[hooks]
# Pre-dispatch: create the worktree (or any other per-task setup).
# Env vars exposed: $TASK_ID, $TASK_WORKING_DIR, $TASK_SOURCE_WORKING_DIR, $TASK_MODEL,
# $ATTEMPT, $SESSION_ID.
# Leave blank if your tasks don't need a worktree.
pre_dispatch_command  = ""
pre_dispatch_timeout_s = 120
post_dispatch_command  = ""
post_dispatch_timeout_s = 60
```

That's enough. The 5h and weekly throttle thresholds (`[dispatch_pct.*]`)
and every other setting come from the defaults. There is no plan setting:
the throttle works from the utilization percentages `claude /usage`
reports, which are already relative to the account's tier.

How many tasks run at once is set per account, not in this file. Each
account reads `<config_dir>/runner-account.toml`, and its
`[concurrency].max_concurrency` (1 when the file or the key is missing)
caps the tasks that run through that account. The queue runs up to the sum
of its accounts' caps, re-read every tick. To let a single-account queue run
three tasks at once:

```toml
# <config_dir>/runner-account.toml
[concurrency]
max_concurrency = 3
```

An empty `config_dir` has no such file, so its account stays at 1.
`claude_runner.toml` may still set `[concurrency].max_concurrency` as a
global cap on the whole queue, and `initial_concurrency` as a cap until a
first task completes, but neither is needed. A global cap below the
accounts' sum holds them under their own caps, so the supervisor logs a
warning naming both numbers. The supervisor logs the ceiling it uses at
start and after each SIGHUP reload. `claude-task-runner account list` and
`supervisor status` print the ceiling the files on disk give: an edit to
an account's `runner-account.toml` reaches the supervisor within a tick,
but an edit to `claude_runner.toml` only after a SIGHUP or a restart
(ADR-0035).

If your pre-dispatch hook creates a git worktree per task, the runner will not
remove those worktrees on its own. `claude-task-runner worktree reclaim`
removes the ones whose task is `completed` and already merged. To have the
supervisor do that periodically, add a `[worktree_reclaim]` block. Set
`periodic = true`, and point `lock_file` at the flock your hook takes. See
ADR-0034 and the "Task worktrees filling the disk" section of the runbook.

## 4. Add a task

The skill way (recommended — picks effort and tools interactively):

```
/runner-add-task
```

Or the CLI:

```sh
claude-task-runner queue add
```

Either path writes a YAML to `todo/<id>.yaml`. Inspect with:

```sh
claude-task-runner queue list
```

A first task's YAML is small:

```yaml
schema_version: 2
id: 001-hello-world
title: Smoke-test the runner
model: claude-haiku-4-5
effort: low
priority: normal
working_dir: /tmp/scratch   # optional; runs in cwd if omitted
allowed_tools: [Read, Bash]
prompt: |
  Print "hello" and exit.
```

### Sandbox scope (--add-dir)

Claude Code sandboxes each dispatched session to its cwd; any
`Read`/`Write`/`Bash` against a path outside that scope is blocked.
The runner widens the scope automatically:

* The queue directory is always passed via `--add-dir <queue>` so
  the agent can reach sources under the queue (papers/, from_people/),
  the sidecar protocol, and the reports/ tree.
* Per-task extras can be declared via `--add-dir <dir>` on
  `queue add` (repeatable). They persist to the task YAML's
  `additional_dirs` list and are merged into each dispatch.

```sh
claude-task-runner queue add \
    --id 007-foo --title "..." --prompt-file /tmp/foo.txt \
    --add-dir /data/cohort-X --add-dir /home/bill/sibling-repo
```

Existing queues need no migration: the queue dir was always reachable
implicitly before; this change just surfaces the same scope through
the CLI and adds the explicit per-task knob.

## 5. Install the watchdog

```sh
claude-task-runner install
```

Run it from the queue directory, or pass `--queue <path>`. It auto-detects
systemd-user vs cron and asks for confirmation before writing anything.

- **systemd:** writes a `--user` unit that runs `supervisor start` for this
  queue, starts it now, and restarts it after a crash. A clean exit
  (`supervisor stop`, or a `drain` once in-flight tasks finish) leaves it
  stopped. If the unit is already running, for example for another queue,
  `install` rewrites it but does not restart it, and says how to.
- **cron:** adds a crontab line that runs `claude-task-runner watchdog tick`
  every minute, and registers this queue in
  `~/.claude_task_runner/queues.json`, replacing any queue registered there
  before. Only one supervisor runs per user, so the watchdog manages one
  queue, as the systemd unit runs one. A tick restarts that queue's
  supervisor when it is not running, however it stopped, and backs off
  exponentially after repeated crashes (ADR-0002). While another supervisor
  holds the per-user lock, such as one a previous `install` started for
  another queue, a tick starts none; `install` says how to hand over.
  `claude-task-runner watchdog queues` shows the registered queue. A tick
  takes the queue's `[watchdog]` settings from the config `install --config`
  recorded, else from `<queue>/claude_runner.toml`, and starts the
  supervisor with the same file.

## 6. Start the supervisor

With a watchdog installed there is nothing to run. systemd started the
supervisor in step 5, and cron's next tick starts it within a minute.
Check it with:

```sh
claude-task-runner supervisor status
```

If a cron watchdog has not started it after a minute,
`~/.claude_task_runner/watchdog.log` says why.

Without a watchdog, start the supervisor yourself:

```sh
claude-task-runner supervisor start
```

This runs in the foreground and logs to stderr. Only one supervisor runs
per user, so once a watchdog has started one, this command fails with
`another supervisor is already running`.

## 7. Watch the queue drain

```
/runner-status        # in-Claude skill — preferred
```

…or directly:

```sh
claude-task-runner queue states --status running --status completed --status failed
```

When the first task is `completed`, the setup is done.

## Health check anytime

```sh
claude-task-runner doctor
```

Runs the self-diagnostic battery — verifies that `claude` is on PATH,
the `claude /usage` parser still works against the current CLI version,
the supervisor lock is consistent, and the queue YAMLs parse.

## What to do next

* Read `docs/runbook.md` for the recipes that handle common
  oncall situations (drift detection, hung tasks, etc.).
* Read `docs/architecture.md` for the component map.
* Read `docs/decisions/` if you want to know why a piece of the runner
  works the way it does.
