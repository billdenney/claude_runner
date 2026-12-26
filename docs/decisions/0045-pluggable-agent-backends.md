# ADR-0045: The worker is a pluggable backend; `claude` and `agy` are its first two

- **Date:** 2026-12-12
- **Status:** accepted
- **Related:** ADR-0005 (resume), ADR-0010 (effort levels are TOML-driven),
  ADR-0022 (the throttle), ADR-0024 (session affinity), ADR-0035 (per-account
  caps), ADR-0038 (a reading may have no five-hour window), ADR-0044 (the triage
  worker is a second `claude` spawn and goes through the same interface)

## Context

The runner drives one agent CLI, `claude` (Claude Code). The operator asked that
it drive any agent CLI, "in a pluggable way", starting with `agy` (the Google
Antigravity CLI) and adding other services later without a core change. `agy`
serves Gemini models and also Claude models (Opus 5.5, Sonnet 5.5), so two
requirements follow from the request:

- a new service is a separate Python package, discovered at run time;
- a task that names a Claude model can be served by a native `claude` account or
  by an `agy` account, and dispatch chooses between them.

### What the runner assumes about `claude` today

Checked against the code on 2026-12-12. Paths are under `src/claude_task_runner/`.

| Coupling | Where | Shape |
|---|---|---|
| Worker argv | `runner/dispatcher.py` `build_argv` (one builder, one caller, `_task_spawn`) | `--print --output-format=stream-json --verbose --permission-mode acceptEdits --settings <json>`, `--model`, `--effort`, `--allowedTools`, `--add-dir`, `--resume`, `--`, prompt |
| Environment | `dispatcher._account_spawn`, repeated in `usage/capture._build_spawn_env` | `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_OAUTH_TOKEN`; the same two in the `sudo -n -u … env` prefix |
| Stream | `runner/stream.py`; the dispatcher reads only `StreamSummary` and ticks its heartbeat once per yielded event | `system/init` gives the session id, `assistant.message.usage` gives tokens, `result` gives `stop_reason`, `is_error`, `total_cost_usd` |
| Run outcome | `dispatcher._SUCCESS_STOP_REASONS` | `{end_turn, result, stop_sequence}`; no run-level error classifier exists |
| Resume | `runner/session.py` `session_jsonl_exists` | scans `~/.claude/projects/*/<id>.jsonl` and **never looks in the account's own `config_dir`**: `plan_next_spawn` has two callers (`orchestrator`, `force_dispatch`), and neither passes the directory |
| Quota | `usage/*`: the `/usage` TUI scraped through pexpect and pyte, or the `anthropic-ratelimit-unified-*` headers; OAuth files in `config_dir` | one reading per account: one five-hour window, one weekly window |
| Throttle state | `supervisor/states.py` `AccountState`, `SupervisorSnapshot.accounts: dict[str, AccountState]`, `InFlightRecord`, `account_dispatch.choose_account` | keyed by account name; `Task.model` is never consulted |
| Models, effort | `runner/effort_levels.py` over `[effort_levels]` (model to levels, Anthropic names) | validated by the selector, `queue add`, both force-dispatch paths, the doctor |
| Account state | `claude_init.ensure_initialized` edits `<config_dir>/.claude.json`; `install_skills_cmd` links skills into `~/.claude/skills` | |
| Hooks and skills | nothing in the runner installs or assumes a `PreToolUse` hook; the operator's `git-guard.sh` rides in claude-setup's `settings.json` | the runner only injects `permissions.allow` rules |

Already backend-neutral: `runner/hooks.py` (the pre- and post-dispatch shell
hooks), `runner/add_dirs.py`, `spawn_gate`, `heartbeat`, `caps`, worker identity
by `/proc`, `throttle.decision.decide` and `throttle.policy.resolve` (pure
functions of one reading), the queue and sidecar machinery. There is no plugin
mechanism in the repository (ADR-0012 rejected entry points for failure
classifiers), and `requires-python` is 3.11.

### What `agy` does

Verified on 2026-12-12 against `agy` 1.5.29 with trivial prompts in empty
temporary directories. Fixtures are in `tests/fixtures/agy/`.

- **Invocation.** `agy --print=<prompt> --output-format=stream-json --model <id>
  [--effort <level>] [--mode accept-edits] [--settings <json>] [--add-dir <dir>]
  [--resume <conversation-id>]`. The `--print=<prompt>` form takes a prompt that
  starts with `--`. `--verbose` is not needed.
- **Stream.** Newline-delimited JSON with three kinds of event: `init` (carries
  `conversation_id`, `model`, `cwd`, the tool names), `step_update` (a `step_type`
  of `user_input`, `agent_response` or `tool`, a `state` of `ACTIVE`, `DONE` or
  `ERROR`, `text_delta`, `tool_name`, and on a finished `agent_response` a
  `usage` of `input_tokens`, `output_tokens`, `thinking_tokens`,
  `cache_read_tokens`), and `result` (`status` `SUCCESS` or `ERROR`, `response`,
  `num_turns`, summed `usage`). `thinking_tokens` is a part of `output_tokens`:
  `total_tokens` equals input plus output. There is no cost field.
- **Models and effort.** `agy models` lists `gemini-4-{neon,hydrogen}-{low,medium,
  high,xhigh}`, `gemini-4-carbon-{low,medium,high}`, `gemini-pro-orchestrator{,-neon,
  -argon}`, `claude-opus-5-5-{low,medium,high}` and `claude-sonnet-5-5-{low,medium,
  high}`. The bare ids `claude-opus-5-5`, `claude-sonnet-5-5` and
  `gemini-4-hydrogen` are accepted with `--effort`. A suffixed id with `--effort`
  is refused (`conflicts with --effort`), and so is an effort the model lacks:
  `claude-opus-5-5 --effort xhigh` exits 1 with `has no "xhigh" effort
  (available: low, medium, high)`. **`agy` never downgrades an effort itself.**
- **Resume.** `--resume <conversation-id>` continues a conversation from a
  different directory and with a different `--model`; an unknown id exits 1
  (`conversation "<id>" not found`). Conversations are stored per `HOME` as
  `~/.gemini/antigravity-cli/conversations/<id>.db`.
- **Account isolation.** State lives under `$HOME/.gemini`; `HOME=<other dir>`
  gives a separate login (`Please sign in to view account usage`). The variables
  `GEMINI_CLI_HOME`, `AGY_HOME` and `ANTIGRAVITY_HOME` have no effect.
- **Quota.** `agy usage --json` makes no model call and returns
  `command.data.groups[]`, each with `name` and `buckets[]` of `id`
  (`gemini-weekly`, `gemini-5h`, `3p-weekly`, `3p-5h`), `window` (`weekly` or
  `5h`), `remaining_fraction` and an optional `reset_time` (absent while a bucket
  is full). "Gemini Models" and "Claude and GPT models" are the two pools. Within a
  pool every model shares one weekly and one five-hour limit.
- **Permissions.** In headless mode a command with no allow rule is refused (exit
  0, empty `response`, a `jetski: no output produced` line on stderr).
  `--settings '{"permissions":{"allow":["command(git)"],"deny":["command(git
  status)"]}}'` is honoured: an allow rule matches the command and its arguments,
  a deny rule wins. `--settings` accepts no `hooks` key.
- **Hooks.** A `hooks.json` is read from `.agents/` in the workspace, from
  `~/.gemini/config/`, and **from `<dir>/.agents/` of every `--add-dir <dir>`**.
  A `PreToolUse` hook gets `{toolCall:{name,args}, conversationId, cwd, …}` on
  stdin and answers `{"decision":"deny","reason":…}`; a `deny` blocks the tool
  (`tool call denied by pre-tool hook: <reason>`), including under a `*` matcher
  (seen for `run_command` and `write_file`). `ask` is a refusal in headless mode.
  **A user or workspace hook that cannot run (missing script, timeout, invalid
  JSON, an unknown decision) fails open**, and the command runs; verified for a
  missing script.
- **Skills.** `<root>/.agents/skills/<name>/SKILL.md` is loaded from the
  workspace and from an `--add-dir` root; the format is Claude's (frontmatter
  `name` and `description`).
- **Not verified.** The `result` or stderr shape on quota exhaustion, on
  authentication expiry mid-run and on a rate-limited turn; whether a hook fires
  inside a subagent (the changelog says its input carries `rootConversationId`
  there); the tool names a hook sees for every file and search tool. A live run
  on 2026-12-12 saw `read_file`, `run_command` and `write_file` across a prompt that
  created, viewed, listed, searched and edited a file and ran a command; the
  guard's other default names are the likely ones and the live test (§8) reports
  any a hook sees that the list lacks. The first two are recorded as open.

## Decision

### 1. The backend interface

`claude_task_runner.backends.base.Backend` is a `Protocol` with a class attribute
`api_version = 1`, and the runner calls only these methods. Everything in the
table above that is `claude`-shaped goes behind one of them.

| Member | Replaces | Contract |
|---|---|---|
| `name`, `data_egress`, `api_version`, `settings_model` (class attributes) | `[claude]`, `ClaudeSettings` | the name accounts use, who receives the prompts and files (shown in `account list` and the doctor), the interface version, and the pydantic model of the backend's `[backends.<name>]` table (`None` for `claude`, which keeps `[claude]`) |
| `default_executable(settings)` | `[claude].executable` | the executable to start |
| `account_env(config_dir) -> dict` | `_account_spawn`'s environment, `usage/capture._build_spawn_env` | the variables to add to the worker's environment for the account, in the order the `sudo -n -u … env` prefix names them; raises `BackendUnavailable` when the account cannot start a worker (the directory is missing, not signed in) |
| `build_argv(request) -> list[str]` | `build_argv` | the full argv for one attempt (`SpawnRequest`: task, plan, executable, add-dirs, and the model and effort `resolve_model` served, which are what the worker is started with) |
| `parse_lines(lines, summary=) -> Iterator[Event]` | `stream.parse_lines` | yields the normalised events of §4, mutating a `StreamSummary` |
| `session_exists(session_id, config_dir, linux_user) -> bool` | `session_jsonl_exists` | whether a resume of this session id can work for this account, whose workers run as `linux_user` (none: the supervisor's own user) |
| `usage_source(settings, queue_path, config_dir) -> UsageSource` | `cli/supervisor_cmd` builders | the account's source of quota readings; for a pooled backend one `read()` yields one `UsageReading` per pool (§6) |
| `resolve_model(model, effort, settings) -> ModelResolution \| Refusal` | `effort_levels.validate_effort` | the backend's model id, effort, quota pool, or a typed refusal (§5, §7) |
| `capabilities(config_dir, settings) -> Capabilities` | nothing | what the backend can honour for this account now: `skills`, `git_guard` (§8), with a reason for each it cannot |
| `prepare(config_dir, working_dir)` | `claude_init.ensure_initialized` | per-run setup, idempotent (the trust and onboarding keys for `claude`; the guard and skills root for `agy`) |
| `doctor_checks(settings, queue_dir) -> list[callable]` | `claude_binary`, `effort_levels_cli` | the backend's own checks, run for each backend an account uses; `queue_dir` is the queue the doctor was asked about, which may not exist |

Three members came with the second backend: `pools(table)` (the quota pools a
backend's table names; empty for one quota), `check_task(task)` (a task field the
backend has no meaning for, refused, never ignored) and `after_run(config_dir,
account, settings)` (whether the guard the worker ran under is as built; §8). A fourth,
`repair_after_run(task_id, queue_dir, linux_user, settings)`, came later (see the
amendment on file modes).
`usage_source` takes the account, so a pooled backend's source reads its pool, and
`prepare` takes the request (the task, the account, the settings).
`plan_next_spawn` takes the backend's `session_exists` for the account it dispatches
through. The dispatch backstop, force dispatch, `queue add`, `queue list` and the doctor
ask `resolve_model`, and so does the selector's per-tick check of a queue with a
non-`claude` account (`routing.hold_reason`, which asks every account the question
dispatch asks, so a task is admitted exactly when some account may run it and
`choose_account` never picks one that may not); a queue of `claude` accounts keeps its
`[effort_levels]` check as the whole check. What `resolve_model` returns is passed to
the dispatch and into the argv, so a backend that maps an effort is never silently
ignored, and the dispatch log names both pairs when they differ.

A backend that is off, not installed or does not load is a typed refusal
(`backend_unavailable`), never an exception: the settings refuse it at load when a
queue names it, a registry clash between two plugins fails only a queue that names the
name, `supervisor start` exits 78 naming it, and the dispatch thread parks the task.
The backend of a running worker is recorded in its task state (`TaskState.backend`,
written only for a backend other than `claude`, so a claude-only deployment writes no
new key), so adoption after a restart reads its stream with the backend that started
it, whether or not the account still exists.

The dispatcher, the supervisor and the selector call these; no module outside
`backends/` names a flag, an environment variable or a stream shape of one
backend. The normalised stream types (`StreamSummary` and its events) stay in
`runner/stream.py`, where the dispatcher already reads them, and the interface
types (`Refusal`, `ModelResolution`, `Capabilities`, `SpawnRequest`) live in
`backends/base.py`.

### 2. Discovery

Backends are found through the entry-point group `claude_task_runner.backends`.
The two built-ins are registered **in this package's own `pyproject.toml`** in
that group, exactly as a third-party package registers its own:

```toml
[project.entry-points."claude_task_runner.backends"]
claude = "claude_task_runner.backends.claude:ClaudeBackend"
agy = "claude_task_runner.backends.agy:AgyBackend"
```

A new service is a package with one such entry. Core code is not edited.

- **A stale install must not break the supervisor.** An editable install records
  its entry points when it is installed, so a deploy that pulls this change and
  restarts without reinstalling would find no `claude` backend. The loader merges
  an in-code table of the same two specs for names the metadata lacks, and a test
  fails if the table differs from `pyproject.toml`. The doctor warns when the
  metadata lacks a built-in ("reinstall to refresh entry points").
- **Loading is by name and lazy.** A backend is imported when an account names it
  or when the doctor lists backends. A plugin that fails to import, or whose
  `api_version` is not 1, is an error that names the distribution and the
  account, raised at configuration load. It never takes down an unrelated
  account.
- **Names are unique.** Two distributions claiming one name is an error that
  names both.

### 3. Accounts and configuration

- `[[accounts]]` gains `backend` (default `"claude"`). A block with no `backend`
  is `claude`, so every existing queue TOML loads unchanged and a legacy
  `[claude].config_dir` still synthesises the `default` account.
- `config_dir` keeps its key and means "the account's state root", defined by the
  backend: for `claude` it is `CLAUDE_CONFIG_DIR` (empty is `~/.claude`); for
  `agy` it is the `HOME` the worker runs with (empty is the supervisor's own
  `HOME`). `linux_user` works for every backend.
- `runner-account.toml` is read from the directory the account's backend names
  (`backend.policy_dir(account, settings)`): the `config_dir` itself for `claude`, as
  today. A backend whose `config_dir` is its worker's home keeps the file where the
  operator owns it, since that home may be one the supervisor cannot enter (a mode-0750
  home turned every load into a transient broken account) and the worker should not write
  the policy that throttles it: `agy` reads it from below its state directory (part 2).
- `[claude]` stays and is the `claude` backend's table. Every other backend's
  settings are `[backends.<name>]`, validated by that backend's `settings_model`
  at load, so a misspelt key is an error naming the table. `Settings.backends` is
  a `dict[str, dict]` until a backend validates its own entry.
- A backend other than `claude` must be switched on: `[backends.<name>].enabled =
  true`. An account naming a backend that is off is a load error. `agy` sends
  its input to Google; the account block and the switch are the operator's
  explicit statement that this queue may use it.

### 4. Normalised stream events

The dispatcher already consumes only `StreamSummary` and one yielded event per
heartbeat tick, so the normalised form is the existing one: `SystemInitEvent`
(session id), `ThinkingEvent`, `AssistantMessageEvent`, `UserMessageEvent`,
`ResultEvent(stop_reason, is_error, cost_usd, final_usage)`. The run outcome
rule (`_SUCCESS_STOP_REASONS`) moves to `ResultEvent` semantics: a backend maps
its terminal status to `end_turn` or to an error stop reason.

`agy` maps as follows. `init` gives `SystemInitEvent(conversation_id)`. A
`step_update` of a tool going `ACTIVE` gives `AssistantMessageEvent` and going
`DONE` or `ERROR` gives `UserMessageEvent`, so each tool step ticks the
heartbeat; a finished `agent_response` gives `AssistantMessageEvent` and its
`usage` is added to the running total (`input_tokens`, `output_tokens`,
`cache_read_tokens`; `thinking_tokens` is already inside `output_tokens` and is
not added again). `result.status` `SUCCESS` gives `end_turn` and `ERROR` gives
`stop_reason="error"` with `is_error`; `cost_usd` is `0.0` because `agy` reports
none. An unknown `event` or `step_type` is skipped and counted exactly as an
unknown `claude` event type is, so a format change shows as drift.

### 5. Models, effort and the quota pool

`resolve_model(model, effort)` answers for one backend. For `claude` it is
today's `validate_effort` over `[effort_levels]` with the same error text.

For `agy`, `[backends.agy.models.<runner-model>]` maps a model name a task uses
to the `agy` id and its pool, with built-in defaults for the models `agy models`
lists:

```toml
[backends.agy.models.claude-opus-5-5]
agy_model = "claude-opus-5-5"     # the bare id; the effort is passed as --effort
pool = "3p"                       # bucket-id prefix of "Claude and GPT models"
efforts = ["low", "medium", "high"]

[backends.agy.models.claude-opus-5-5.effort_map]
# xhigh = "high"                  # absent by default: an xhigh task is refused
```

- The runner's effort is passed to `agy` as `--effort <effort>` and the bare model
  id is used, so one table row covers the `-low`, `-medium` and `-high` ids.
- **No silent downgrade.** An effort outside `efforts` and outside `effort_map`
  is `Refusal(effort_unsupported)` that names the effort and the available set.
  A mapping such as `xhigh = "high"` is the operator's explicit choice; the
  dispatch log line names the task's effort and the one applied.
- A model that no row names is `Refusal(model_unsupported)`.
- The doctor cross-checks the rows against `agy models` (every `agy_model`
  exists and every listed effort has its suffixed id) without a model call.

`Task.model` keeps its default (`claude-opus-5-5`); a task naming
`gemini-4-hydrogen` can be served only by an `agy` account.

### 6. Quota pools: one account per pool

The throttle, the caps, the pause markers and session affinity are all per account
already, and `agy` has two pools per login with separate weekly and five-hour limits
(`gemini` and `3p`, the Claude and GPT models). So the throttle keys on
(account, pool) by making each pool **an account**: an `[[accounts]]` block for a
backend with pools that names no `pool` stands for one account per pool, named
`<name>.<pool>` (`work-agy.3p`, `work-agy.gemini`) and sharing the block's
`config_dir` (the `HOME`) and `linux_user`. The expansion happens when the settings
load (`Backend.pools`), so everything downstream sees ordinary accounts; a block that
names its `pool` is kept as written, and a backend with one quota is never expanded.
This replaces an earlier sketch of "lanes" keyed inside the snapshot: it needs no new
key in the supervisor's state, no schema bump and no change to the state machine,
and it costs the operator nothing, since the block is still one block.

- `AccountSettings.pool` and `ResolvedAccount.pool` carry the pool. A task's model
  decides which pool it draws on (`ModelResolution.pool`), and `choose_account` skips
  an account whose pool is another (§7).
- **The usage source** reads the pool its account names. `agy usage --json` makes no
  model call; a poll runs it once per pool account. The pool is the common prefix of a
  group's bucket ids; a group whose buckets disagree, or an answer of another shape,
  is format drift. The `weekly` bucket is `seven_day`, the `5h` bucket is `five_hour`,
  `utilization_pct = round((1 - remaining_fraction) * 100)`, and a missing
  `reset_time` gives `resets_at = None` (the degrade the model already allows). A
  pool with no five-hour bucket reports `five_hour = None` (ADR-0038). Not being
  signed in is a login failure (`UsageApiAuthExpired`, the account goes to
  `ERROR_DRIFT`); a binary that will not start or a slow run are the existing
  spawn and timeout errors.
- **Concurrency, pause, affinity.** Each pool account has its own `max_concurrency`
  (read from below `<state_dir>`, the operator's directory, not the worker's home) and
  its own pause marker;
  `account pause` names a pool account. A session is affined to the pool account that
  made it. Resuming on the other pool of the same login would work (verified: a
  conversation resumes with another model), but the affinity gate does not know that, so
  a task whose session was made on one pool waits for that pool or is released by the
  affinity TTL. A pin names a pool account: `account: work-agy.3p`.

  > **Amended (2026-12-19):** the pool accounts of one block no longer share one policy
  > file. Each looks first for `<state_dir>/<account name>/runner-account.toml` and falls
  > back to the block's `<state_dir>/<block name>/runner-account.toml` when its own
  > directory holds none, so one pool can carry its own `max_concurrency` and
  > `[dispatch_pct.*]` while the other keeps the block's.
- **Cost.** A pool that is throttled because of other users' demand (the five-hour limit
  "depends on global demand") is throttled with no work of ours behind it; that is the
  existing throttle behaviour.

### 7. Routing, preference and typed refusals

Two different questions, answered in this order:

1. **Eligibility** is static: can any account's backend serve this task at all?
   `resolve_model` and `capabilities` are asked for every configured account's
   backend. If no account is eligible the task is parked `deferred`, with a
   `deferred_reason` that names each backend's typed refusal. With `claude`
   accounts only the text is today's (`invalid effort: …`). A task whose reason
   was one of these is released when the configuration changes, as ADR-0010's
   effort parking is.
2. **Availability** is dynamic: among the eligible lanes, the throttle state, the
   caps and the pause markers decide, as now.

Among available lanes, `choose_account` takes the first group in
`[dispatch].backend_order` that has one (`["claude", "agy"]` means native
accounts first and `agy` when they are throttled, at capacity, paused or have no
reading), and inside a group the existing order (lowest five-hour utilisation,
then weekly, then name). A backend that is not listed ranks after those that are;
with no `backend_order` every eligible lane competes by the existing order,
which is today's behaviour. A task pinned with `task.account`, or affined to a
session, keeps its account; the pin and the affinity are checked for eligibility
first and a refusal is reported, never bypassed.

`Refusal(code, detail)` is the one typed reason, and it appears in the dispatch
log, in `deferred_reason` and in `account list`. The codes:
`model_unsupported`, `effort_unsupported`, `capability_missing` (with the
capability), `unsupported_task_field` (a field the backend cannot honour),
`backend_disabled`, `backend_unavailable`.

### 8. Capabilities, and the hard safety gate

A task states what it needs: **`Task.needs_capabilities`**, a list of names from
the capability registry (`Capability`: `skills` and `git_guard`), defaulting to
both (every queue task works in a git worktree and may commit and push, and the
agent skills carry the sidecar protocol). A task that needs neither writes
`needs_capabilities: []`. Existing task YAMLs have no field and read as both,
which `claude` always has. The field is not named `needs` because `Task.requires`
(ADR-0030, the readiness gates) already exists on the same object. A name outside
the registry is a typed error when the task loads (`UnknownCapability`, which
lists the registry), never ignored, and a test iterates the registry so that a
capability added later cannot be left without a backend answer.

A backend reports `Capabilities` per account, and the dispatcher checks the
task's `needs_capabilities` against it **before** the spawn. A missing capability is
`Refusal(capability_missing)`; the task is not run degraded, on any backend.
`Task.allowed_tools` (Claude tool names) has no meaning for another backend and
is `unsupported_task_field` there; it is never ignored. *For `agy`, see the
2026-12-18 amendment: the names are honoured through an operator table, and a name
outside it is still refused.*

**An `agy` worker runs as its own Linux user (operator's decision, 2026-12-12).** An
`[[accounts]]` block that names `agy` and no `linux_user` is refused when the
settings load, with an error that names the account and points to the runbook;
there is no same-user mode and no warn-only mode. A dispatch is refused again
(`DispatchError`) when the account's `linux_user` is none or the supervisor's own,
which backs up a settings object built another way.

*Threat model.* The guard is a hook that `agy` runs as the worker's own user, for each
tool call. It stops a **model** from running the forbidden git commands (rebase,
amend, force-push, squash, `gh` and `glab` writes) and from the obvious ways round
that. It is **not isolation from a hostile agent**: a hook that denies a `cat` cannot
stop `python -c "open(...)"`, a text match on a command line cannot know what a
script it runs will do, and a hook run by the same user that the worker is can be
rewritten by it. Claude Code's own hook, which the operator relies on today, has the
same limit. What makes the guard hold against a worker that tries to get past it is
Unix permissions, and so the separate user:

- the hook root and the state directory above it are **owned by the operator, readable
  and not writable by the `agy` user**, and so is everything the hook runs: the
  runner builds the root with a **copy** of the guard (`guard.py`, standard library
  only, run as `<python> -I`) and a copy of the operator's `git-guard.sh`, so nothing
  the hook executes is in the runner's source tree or in the operator's home;
- the `agy` user cannot read the operator's home, so the credentials in it
  (`~/.claude*/.credentials.json`, `oauth-token`, `~/.config/hp-llm`, `~/.ssh`) never
  reach a prompt that is sent to Google;
- the supervisor's environment does not cross `sudo`: the worker gets only `HOME`,
  `TASK_ID`, and its per-task on-disk `TMPDIR`/`TMP`/`TEMP` under the worker's work root
  (or home) so R / `rxode2` temp files never fill a small `/tmp` tmpfs (no `GITLAB_PAT`,
  `GH_TOKEN`, `ANTHROPIC_*`, `CLAUDE_CODE_OAUTH_TOKEN`, no `hp-llm` key), and `agy usage`
  and `agy models` get only `HOME`;
- the worker's workspace is **a clone its user owns, not a linked worktree**. A
  `git worktree` has no repository of its own: its objects, refs, `config` and `hooks/`
  are in the operator's `.git`, so write access to it is write access to the
  operator's repository, including a hook that would run as the operator. The runner
  checks the workspace before it starts a worker (`backends.agy.workspace`) and refuses
  one that is not a plain directory owned by the `agy` user, or that is in a working tree
  whose `.git` is a file (a linked worktree), a symlink, or owned by someone else. The tree
  is the nearest directory at or above the workspace, by its real path, that holds a
  `.git`, so a subdirectory of a linked worktree, or a path through a symlinked parent, is
  refused as the worktree itself is. **A workspace may not be the worker user's home, a
  directory that holds it, or a place inside the home's `.gemini` or the runner's state
  directory** (real paths are compared, so a symlinked parent that leads there is
  caught): the user owns its own home, so the ownership rule alone lets it through, and
  its sign-in and the hook roots are there. A subdirectory of the home (`~/work/repo`)
  is the normal case and is allowed; the refusal says which rule and suggests one. The
  guard's refusal of a written expansion at the home is the second layer. The queue's
  pre-dispatch hook makes the clone; it is told what it needs through `TASK_BACKEND`,
  `TASK_ACCOUNT`, `TASK_LINUX_USER` and `TASK_WORKING_DIR` (the contract is in the
  runbook), so a hook that was never updated fails loudly instead of breaking the
  isolation;
- **the supervisor never runs git on that clone as itself.** The clone's `.git/config` is
  the `agy` user's to write, and git runs the commands that config names
  (`core.fsmonitor`, hooks, an external diff). The dispatcher's own git calls on it (the
  HEAD snapshot and the output-evidence checks: a new commit, uncommitted paths, unpushed
  commits) run as `sudo -n -u <user> env HOME=<home> git -C <clone> …` from `/`, with
  only `PATH` of the supervisor's environment reaching sudo. A failure to run them is a
  `WorkspaceGitError`, never an empty answer: a snapshot that fails defers the dispatch,
  and a run whose workspace cannot be inspected is failed as `workspace_git_failed`
  instead of being called completed. **A queue hook that runs git in such a workspace has
  to do the same**; both hooks are given `TASK_BACKEND`, `TASK_ACCOUNT` and
  `TASK_LINUX_USER` for it (the runbook has the contract);
- the doctor's `agy_isolation` check first runs `sudo -n -u <user> true`, then asks, as the
  `agy` user, whether it can read and enter the state directory, each account directory
  and each root in it (and enter every directory above them), which a directory made under
  a restrictive umask would not allow (the runner creates the ones it makes mode 0755,
  whatever its umask, and leaves one that exists as the operator set it); whether it can
  read the operator's credentials, write the state directory
  or any directory above it up to `/`, an account directory or a hook root, write the
  interpreter, the shell or the `agy` binary the hook and worker run (or the directories
  they are in), or write anything at all under an operator repository
  (`[backends.agy].operator_repos`, searched with `find -writable` as that user); any yes
  is a FAIL. So is a probe that could not be made (sudo refused, a timeout, an answer that
  is not yes or no), a repository that is not there, and an empty `operator_repos`: an
  isolation that was checked in part is not known to hold.
  When no `unreadable_paths` entry matches a file (or none is configured) the credential
  check asked about nothing, and the result is a WARN; when only some do not match, the PASS
  names them, since the shipped defaults name credentials a host may lack.

The textual self-protection below, and the restriction of the read tools, are
**defence in depth**, not the barrier. They make the obvious ways round the guard
fail loudly and stop a model from wandering, which is worth having, and they do not
replace the permissions above.

*The hook.* `agy` runs a `PreToolUse` hook for every tool call and blocks the call on a
deny, but it runs a hook that cannot start, times out or prints invalid JSON as if it
said nothing. So:

- the runner builds `<state_dir>/<account>/root-<digest>/` (the digest covers every file
  in it but `hooks.json`) with `.agents/hooks.json`, `guard.py`, `git-guard.sh`,
  `guard.json` and `skills/`, read-only, outside every workspace and every home, and
  passes it as `--add-dir`. `--settings` cannot carry hooks, and a workspace `.agents/`
  would put an untracked file in the task's repository. `[backends.agy].state_dir`
  defaults to `/var/lib/claude_task_runner/agy`, since the `agy` user cannot enter `~`;
- `hooks.json` has one `PreToolUse` group with matcher `*`. Its command is
  `<guard_python> -I <root>/.agents/guard.py <root>/.agents/guard.json || printf
  '{"decision":"deny",…}'`. `-I` isolates the interpreter: no `PYTHON*` variables, no
  user site, and neither the working directory nor the script's directory on
  `sys.path`, so a module a worker puts in its workspace is not imported. (The first
  version ran `python -s -m …`, which put the working directory first on `sys.path`: a
  `claude_task_runner/` package in the workspace would have shadowed the guard.) The
  printed deny covers a guard that cannot start, since `agy` fails such a hook **open**.
  The guard holds its whole run (reading the payload, expanding the globs in a command,
  the operator's guard) to a 15 s budget with an interval timer, inside the hook's 25 s,
  and a call it could not judge in time is **denied by the guard** with that reason, not
  let through by `agy`'s timeout. It gives `git-guard.sh` 12 s, and that script answers
  within its own 8 s (`GIT_GUARD_TIMEOUT_S`, which the guard sets). It starts the script
  from `/`, not the worker's directory, with `GIT_GUARD_PYTHON` set to the interpreter the
  hook itself runs under;
- the guard is an adapter and holds no git rules. For `run_command` it runs the operator's
  `git-guard.sh --headless` on the payload that script already reads and takes its
  one-line verdict (`{"verdict":"allow"}` or `{"verdict":"deny","reason":…}`; an ask
  is already a deny there); anything else, a non-zero exit, no output or two lines, is a
  deny. The rules, and the decision that an ask is a deny when nobody can answer, stay
  in `git-guard.sh`, which is claude-setup's and the operator's;
- the guard **denies by default**: it allows only the tool names in
  `[backends.agy].guard_allowed_tools`, so a tool added to `agy` later (a browser, MCP,
  subagent, schedule or notebook-execution tool) is refused until the operator adds it;
- the read tools (`read_file`, `view_file`, `list_dir`, `find_by_name`, `grep_search`)
  may read only the workspace (the payload's `workspacePaths`, which lists the
  directories added with `--add-dir`) and `[backends.agy].read_roots`, after `~`,
  `$HOME`, `..` and symlinks are resolved. Each has a closed schema of the arguments it
  takes (`guard.READ_TOOL_SCHEMA`, pinned by a test): **an argument the guard does not
  know is a deny**, since it cannot tell whether that argument names something to read.
  Only `read_file(Path)` has been seen in a hook payload; the other four use the argument
  names of Antigravity's tool definitions, unverified, and a mismatch costs a refused
  call. What remains is that `run_command` can read anything the user can, which is why
  the user is separate;
- a write to the state directory or `agy`'s own configuration, a `hooks.json` written
  anywhere (judged by the name the tool was given as well as the one it resolves to, so a
  symlink called `hooks.json` is refused, as is any write through a symlinked `.agents`),
  and a shell command that names any of them through `~`, `~user`, `$HOME`, `$PWD` (read as
  the working directory and as the directory of each `cd`),
  `..`, a glob, a brace expression (`~/{.gemini,x}`), `mv`, `chmod -R`, quote-splitting, or
  a bare name taken from the working directory or from the directory of a `cd` in the
  command (`cd ~ && rm -rf .gemini`) is denied. A command whose brace expressions make more
  than 512 words is denied, since the guard cannot say what it names. So is a command with a
  ANSI-C string it cannot decode (unterminated, an escape with no digits, a NUL); one it can
  is decoded and the line judged by what it spells (`~/$'\056gemini'/s` is `~/.gemini/s`,
  `grep $'\t' f` is a grep), and `$"..."` is read as `"..."`. A `${...}` with an operator
  (`${x%.txt}`, `${HOME:-/x}`) is an expansion the guard cannot evaluate, judged as below.
  More than 64 `cd` / `pushd` / `popd` / `-C` on one line is denied at once, and a command
  too complex to judge within the hook's time budget is denied when the alarm goes off.
  A `ln` or symbolic `cp` with the home, or
  any directory above a protected path, among its operands is denied, since the link it makes
  names the protected path afterwards (`ln -s ~ /tmp/h && echo x > /tmp/h/.gemini/s`). A
  directory option (`-C`, `--chdir`, `--directory`: `env`, `make`, `git`, `tar`) is read as
  a `cd` (`env -C ~ tee .gemini/s`, `tar --directory=~ ...`). A glob is read as a pattern,
  component by component, against the protected names, so it names a file that does not
  exist yet (`touch ~/.gemin?/s`, `cp a ~/.g[e]mini/s`); a wildcard does not match a leading
  dot unless `dotglob` is set on the line. A `/proc/<pid or self>/cwd` or `root` path
  (`task/<id>/` too), in any spelling (`//`, `.`, `..`, a glob, a brace expression), names
  the directory of a process, which the guard cannot know: it is denied the moment the
  link is reached, **before any `..` after it is folded** (`/proc/self/cwd/../.gemini/s` is
  the parent of the working directory, not `/proc/self/.gemini`), **in any position** (a
  read such as `readlink /proc/self/cwd` is refused too, not only a written path), and so
  is a `cd` into `/proc`. One tracker follows the directories of the line:
  the working directory, then each `cd` / `pushd` target in turn from where the one before
  left it (`cd ~/x; cd ..` is the home), the home for a `cd` with no argument, `cd -` or
  `popd`, and the directory of each `-C` / `--chdir` / `--directory`; a `cd` with an
  argument is not also the home. **A simple assignment earlier on the line is carried into
  the words that use it** (`d=.gemini; echo x > ~/$d/s`, `x=.gem; ... ${x}ini`,
  `export d=...`, through `;`, `&&` and a `cd`), so what the guard judges is what the line
  writes. A name is evaluated only if it is assigned exactly once by a plain `name=value`
  (or `export` / `declare` / prefix form) and the bare name appears nowhere else on the
  line except as `$name` / `${name}`: `d+=x`, `read d`, `for d in`, `printf -v d`,
  `mapfile`, `getopts`, `unset`, `local`, `let`, `(( ))` and a second assignment leave it
  unevaluated; `declare -n r=d` makes both `r` and `d` unevaluated. After `HOME=...` (plain,
  `export` or prefix) a `~` or `$HOME` is read both as the configured home and as the new
  value, and a refusal by either reading stands; when the new value cannot be evaluated
  (`HOME+=x`, `read HOME`, `unset HOME`, `export HOME`, any other mention of the bare name),
  `~` stands for a place near a protected path. **An expansion the guard cannot evaluate**
  (`$(...)`, backticks, any `$name` or `${name}` that is not `HOME`, `PWD` or an assignment
  above, a `${...}` with an operator) **is refused only where a path is written**: the
  target of a `>`, and **every operand of a command that is not known to only read**. The
  readers are `[`, `[[`, `cat`, `cmp`, `df`, `diff`, `du`, `echo`, `egrep`, `fgrep`, `file`,
  `grep`, `head`, `less`, `ls`, `md5sum`, `more`, `printf`, `readlink`, `realpath`, `rg`,
  `sha1sum`, `sha224sum`, `sha256sum`, `sha384sum`, `sha512sum`, `stat`, `tail`, `test`,
  `type`, `wc`, `which`; `find` without `-exec`, `-execdir`, `-ok`, `-okdir`, `-delete`,
  `-fprint*` or `-fls`; `git` with a reading subcommand (`blame`, `cat-file`, `describe`,
  `diff`, `grep`, `log`, `ls-files`, `ls-tree`, `rev-list`, `rev-parse`, `shortlog`, `show`,
  `status`, and `branch` or `tag` with no operand, `remote -v`) and no `-c`, `--config-env`
  or variable that names a program `git` runs (`GIT_PAGER`, `PAGER`, `GIT_EDITOR`, `EDITOR`,
  `VISUAL`, `GIT_EXTERNAL_DIFF`, `GIT_SSH_COMMAND`, `GIT_ASKPASS`); and the shell's own
  keywords and builtins `:`, `alias`, `break`, `case`, `cd`, `continue`, `declare`, `done`,
  `esac`, `exit`, `export`, `false`, `fi`, `for`, `function`, `in`, `let`, `local`, `popd`,
  `pushd`, `read`, `readonly`, `return`, `select`, `set`, `shift`, `true`, `typeset`,
  `unalias`, `unset`, `wait`. The command a wrapper runs is the one judged: `builtin`,
  `chrt`, `command`, `doas`, `env`, `exec`, `flock`, `ionice`, `nice`, `nohup`, `setsid`,
  `stdbuf`, `sudo`, `time`, `timeout`, `unbuffer`, `xargs`, with their options, the values
  of those options, and the positional arguments some take (`flock`'s lock file, `timeout`'s
  duration); `command -v` and `command -V` run nothing. `sed -i`, `curl -o`, `git clone`,
  `zip`, `sort -o` and any command nobody listed write. A reader that has an option naming a
  file it writes has that value judged as written (`less -o`, `-O`, `--log-file`,
  `--LOG-FILE`; `git diff|log|show --output` and `-o`; `rsync --log-file`, `--write-batch`,
  `--only-write-batch`, `--backup-dir`, `--partial-dir`, `--temp-dir`). The value of `git`'s
  `-m` / `--message` is text, not a path (the file of `-F` is a path), and the body of a
  quoted heredoc (`<<'EOF'`, `<<"EOF"`, `<<\EOF`, `<<-'EOF'`) is data: neither makes a
  command stand for the home because it says `$HOME` or `~`. **A quoted heredoc body is
  judged as a script when any command of the line is a shell** (`ash`, `bash`, `csh`,
  `dash`, `ksh`, `mksh`, `sh`, `tcsh`, `zsh`; `busybox sh`; behind `env` or `sudo` too,
  found with the lexer over the whole line, so a separator inside quotes cannot hide it):
  `sh <<'EOF'`, `cat <<'EOF' | sh`, `cat <<'EOF' > s.sh && bash s.sh`. Each body of the line
  is a command line of its own, judged from the directory the outer line had reached and
  inside the same nesting bound. With no shell on the line a quoted heredoc is data: `cat
  <<'EOF' > notes.md`, `tee`, and one fed to another interpreter (`python`, `perl`, `ruby`,
  `node`) are not read as commands. Of `cp`, `install`, `ln` and `rsync` only the
  last operand, or the one after `-t`, is written (the others are read), of `dd` only `of=`,
  of `mv` every operand (it changes the directory it moves out of too), and a
  `--option=path` or an option with its path attached
  is an operand. **It is refused only when the path starts near a protected one**: at the
  home or at `/proc`, above a protected path, in a directory the
  line has changed to that is the home or above one, or in one the guard cannot evaluate;
  or when the expansion stands for the home: it contains `~`, `$HOME`, `/proc` or a
  protected name (`$(echo ~)`), or its name is assigned, read or looped over by a command
  that does (`d=$(echo ~)/.gemini`, `for d in ~`), or it is `$OLDPWD` or `$DIRSTACK` (or
  `~-` / `~+`) on a line that changes directory; or when literal components after it name
  a protected path (`$x/.gemini/s`, `$x/.gem*/s`), whatever `$x` is; an expansion inside a
  component reads as `*` (`.gem$(echo ini)` is `.gem*`). Reads are not
  refused (`cat /proc/$PID/status`, `cat /home/$USER/.bashrc`, `ls /home/$u`, the source of
  a `cp`), and neither are `cp "$src" dst/`, `mkdir -p "$d"`, `rm -rf "$TMPDIR/x"`,
  `touch $f`, `echo hi > $OUT`, `tar -xf x.tar -C $OUTDIR`, `for f in *.py; do echo $f;
  done`, a `#` comment, and a commit message built by `$(cat <<EOF ...)`. After a `cd`,
  `pushd`, `-C`, `--chdir` or `--directory` to a place the guard cannot evaluate
  (`cd "$(echo ~)"`), a written **literal** relative path (an operand of any command not
  known to only read:
  `git clone u .gemini`, `curl -o .gemini/x u`) whose leading components, read as glob
  patterns, match the trailing components of a protected path (`.gemini/s`,
  `.gemin?/s`, or the state directory's last one or more) is refused too; when the last
  component of the protected path is a generic word (`state`, `build`, ...), its last two
  have to match, so that `state/x` or `build/log` is not; a written path that is itself an
  expansion after such a `cd` (`cd "$d" && echo x > $f`) is refused saying that the guard
  cannot evaluate the directory the line cd's into, and `cd "$d" && cp "$a" b` is not. The
  target of a `cd`, `pushd`, `-C`, `--chdir` or `--directory` is judged like a written path:
  when it could be inside a protected path (literal components after an expansion name one,
  `cd $H/.gemini`; an absolute path whose components match a protected path's with an
  expansion read as `*`, `cd /srv/run/$(echo state)`), every later write on the line is
  refused, literal or not, saying which `cd`; `cd "$(git rev-parse --show-toplevel)/build"`
  is not such a target. The text of each `$(...)`, backtick and `<(...)` / `>(...)` is
  judged as a command line of its own, recursively, from the directory the outer line had
  reached (`echo $(cp f $d/.gemini/x)`, `>(tee ~/$d/x)`); more than four levels deep is
  refused at once. Once `CDPATH` is mentioned on the line (assigned plain, `export`ed or as a
  prefix, with any value, even empty; or `read`, `declare`d, `printf -v`, looped over,
  `+=`, `unset`: any mention counts), a relative `cd` or `pushd` target other than `.`, `..`,
  `./x` and
  `../x` is read as a directory the guard cannot evaluate, since bash looks for it in each
  directory of `CDPATH` (`CDPATH=$HOME cd .gemini && touch x` is refused; `CDPATH= cd build
  && touch out.txt` is not). Every refusal of an expansion names it and says that a literal
  path (or a literal cd) works.
  The path arguments of a write tool are those whose
  name says a path (`Path`, `TargetFile`, ...) at any depth of the arguments, not the ones
  that end as a text (`TargetContent`, `FileContent`); a write tool with an argument that is
  none of a path, a text or a known value (`Overwrite`, `ReplacementChunks`, ...), as read
  tools already do, one with no argument object or no path in it, and a read or shell tool
  with no argument object, are denied;
- `protected_reason`, the text check on a shell command, **does not catch**: a variable set
  outside the command line that is the whole of a path or its start (`export d=~/.gemini` in
  an earlier command, then `echo x > $d/s`; a `CDPATH` inherited from the environment, then
  `cd .gemini && touch x`: the line does not say what `$d` is, and a path
  that starts at the working directory is not near one; `$d` followed by a literal protected
  name is refused whatever it is); a path whose protected part only appears once command
  substitutions or variables are put together with generic literal names (`p=$(echo
  /srv/run); touch $p/state/x`: `state` is an ordinary name, and what `$p` is is not known),
  which sits next to the outside-variable case; paths a command is given where the guard
  does not see them (`echo $(echo ~)/.gemini/x | xargs touch` feeds `touch` on its standard
  input; `flock lock -c 'touch ~/$d/x'` takes a program as text); and a command that runs
  something it does not read (`find ~ -exec ...`, `find ~/.gemini -delete`, `xargs sh -c
  ...`, `sh -c "$c"`, `python -c ...`, `perl -e`, `eval`, a script written by `printf` and
  then run, `git config alias.x '!...'`, `git -c core.pager='tee ~/$d/x' log`, a `GIT_PAGER`
  or `PAGER` set on the line, a heredoc fed to `python`, `perl`, `ruby` or `node`), whose
  effect is in text the guard does not parse. These are
  why it is defence in depth and the barrier is the separate user: none of them gives the
  worker a write to the root, the state directory or the guard's interpreter, which it
  cannot make as that user;

- after each worker the backend checks **every hook root the account has**, not only
  the current one: a setting changed while the worker ran (a skill edited, the guard
  configuration changed) builds a new root and does not make a false tamper, while a
  change to the root the worker ran under fails the run as `guard_tampered` and
  stops the account taking tasks until the operator clears it. Roots other than the
  current one are removed once no dispatch has used them for `[backends.agy].root_retention_s`
  (7 days; a dispatch that finds a root already built sets its time, so a root that has been
  current for a week is not removed the moment a setting supersedes it, while a worker started
  under it still runs): a root is renamed out of the `root-*` names first, so a verification never
  meets one half removed, and a staging or `.pruned-*` directory that a killed process
  left is removed on the next dispatch;
- two dispatches that build the same root at once both succeed: the one whose rename
  loses checks the other's root and uses it. A staging directory is made writable
  again before it is removed.

The capability `git_guard` is reported only when `[backends.agy].git_guard` is set and
the file exists and a self-test passes: one synthetic benign command (`git status`)
must be allowed and one forbidden command (`git push --force`) must be denied, so a
guard broken in either direction fails. The answer is kept by content hash of the
script, not by its mtime and size. **With no `git_guard` setting, `agy` refuses every
task that needs it, which is every task by default.** The same holds if the self-test
fails.

`skills` is reported when the root can be built: the skills named in
`[backends.agy].skills` (default `agent-stop-and-ask`, `agent-bash-patterns`) are
copied, not linked, from `~/.claude/skills`, so the agent cannot edit the source skills;
a skill that is missing is `capability_missing`. A skill written for Claude Code may
name Claude's tools; the capability means "delivered and loadable", not "behaves
identically" (see Consequences).

The worker's allow rules (`permissions.allow`) are the `agy` form of today's four:
`command(git)`, `command(Rscript)`, `command(R)`, `command(make)`, plus
`[backends.agy].allow_commands`.

Residual risks, stated because "hard gate" would otherwise overstate it. A command that
runs a script file the agent wrote (`bash ./x.sh`) is judged by its command line, not its
contents; the Claude guard has the same limit. A hook that is killed by the operating
system rather than failing fails open. Whether hooks fire inside a subagent is
unverified, which is why subagent tools are not on the default allow list. The `agy`
user's own home and workspace are its to change: a worker can alter its own login, its
own clone and what it pushes with its own credentials, and the guard's job there is the
git rules only. `git-guard.sh` used to allow a command whenever it could not run its
checks (no `python3`, an unreadable payload, a crash, a hang past the hook's timeout).
That defect is in claude-setup, which the operator controls, so it was fixed there
(`fix/git-guard-fail-closed`: the guard asks in each of those cases and its checks are
cut off after `GIT_GUARD_TIMEOUT_S`), and the headless verdict mode the adapter reads was
added to the same script, so the adapter carries no translation of the hook's output
and no pre-check of its own. The `agy` pull request is gated on that change landing.

**Live test.** `tests/unit/test_agy_live.py` is the first live test of `agy` (the `live`
marker, `CTR_RUN_LIVE_TESTS=1`, skipped in CI). It sends only fixed trivial prompts from
an empty temporary directory, with synthetic skills, and asserts: a force-push is denied
by the hook through the adapter and the operator's real guard while a harmless command
runs, a tool outside the allow list is denied, the guard root cannot be written, a
`hooks.json` in the workspace does not replace or shadow the guard's, the packaged skills
load, a conversation resumes from another directory, and `agy` refuses an effort a model
lacks. It also records the tool names a hook sees and fails if one is not on the guard's
default list. The checks that need the separate user are skipped, with the reason,
unless `CTR_AGY_TEST_USER` names a user the operator has set up; with one, the tests run
`agy` as that user, so the guard and the workspace-hook tests are tried under the isolation
the runner requires. **Running it that way, with none of the guard tests skipped, is a step
of enabling `agy` on a queue** (the runbook). It passed on 2026-12-12 against `agy` 1.5.29
as the operator (one test is skipped when the model does not call the tool it asks about).
The operator runs it again after an `agy` update.

### 9. Data leaving the machine

`agy` sends the prompt and the files its tools read to Google. The runner changes
nothing about what a task contains. It adds three things: the backend is off
until `[backends.agy].enabled = true`; `account list` shows each account's
backend; the dispatch log line names it. Deciding which queues may use `agy` is
the operator's, and this ADR deploys nothing. Because everything the worker reads
goes to Google, what it can read is limited the way § 8 describes: its own Linux
user, which cannot read the operator's home, an environment of `HOME` alone, and a
workspace that is a clone it owns.

### 10. Compatibility

- An `[[accounts]]` block with no `backend`, every task YAML, and every TOML
  keep working unchanged.
- **The `claude` argv is pinned.** A test builds the argv for a matrix of tasks
  (model, effort, `allowed_tools`, add-dirs, fresh and resume, extra args) with
  the previous `build_argv` kept in the test as a literal oracle, and asserts the
  new `ClaudeBackend` produces the identical list, and the same environment and
  sudo prefix.
- The dispatcher builds the argv through the account's backend; there is no
  `claude`-only builder beside it. The `TestBuildArgv` cases build it through
  `ClaudeBackend`. The `claude_shim` test executable and every `claude_executable=`
  keyword keep working.
- The `usage` command group, `install-skills`, and `[usage].source` remain
  `claude`-specific and are documented as such; an `agy` account is read by its
  backend's source.
- `ClaudeBackend.session_exists` looks in the account's own `config_dir`. The
  code looked only in `~/.claude`, so an account with a non-default `config_dir`
  never resumed (§ Context; in the operator's queue the personal account has
  resumed 19 of 4118 runs against 1422 of 6446 on the default one). That is a
  behaviour change for `claude` accounts, so it is its own pull request
  (`fix/resume-account-config-dir`), which lands first; this work merges it and
  the backend keeps its behaviour.

### 11. Order of work

Two pull requests, the second stacked on the first, after two changes that landed
in their own pull requests first: the resume lookup above, and claude-setup's
fail-closed `git-guard.sh`. This was ordering, not a cut.

1. **The interface and the `claude` backend:** the ADR; `backends/` with the
   interface, the registry and the entry points; `ClaudeBackend` over the existing
   code; `[[accounts]].backend`; the dispatcher, the resume planner, the doctor and
   the usage-source builders calling the interface; `Task.needs_capabilities`; the argv
   pin; no change in behaviour for a `claude`-only configuration.
2. **`agy` and the routing:** `AgyBackend` with its stream parser, usage source, model
   table and guard; one account per pool; `backend_order` and the account-level
   eligibility in `choose_account`, the force path and the selector; the `agy` side of
   the capability checks; the after-run guard check; the live test; the runbook. This
   pull request sets the Status to `accepted`.

## Alternatives considered

- **A subclass hierarchy over `build_argv`.** The argv is the smallest of the
  couplings; the stream, quota and capability couplings need the same boundary.
- **A configuration-only template (`argv = [...]` in TOML).** It cannot express a
  stream parser or a quota source, and it would put a safety gate in a string.
- **Treat each pool as a separate account.** It needs no new key, but the
  operator would declare one `[[accounts]]` block per pool with one shared
  login, session affinity would name the pool, a pause would have to be applied
  twice, and nothing would tie a task's model to its pool. A lane keeps one
  account and derives the pool from the model.
- **Translate the efforts in code (`xhigh` to `high`).** That is the silent
  downgrade the operator ruled out. The mapping is a TOML row the operator writes.
- **Install the guard in `~/.gemini/config/hooks.json`.** It would also bind the
  operator's own interactive `agy`, and the agent can reach it. A per-run
  read-only root is neither.
- **Re-implement the git rules in the adapter.** Two rule sets would drift. The
  rules stay in claude-setup's `git-guard.sh`.
- **Refuse every push-capable task on `agy` for good.** True until the guard is
  configured and passes its self-test, and the default. It is not the permanent
  answer, since `agy` can run a deny-by-default hook.
- **Fail the supervisor when entry-point metadata is stale.** A deploy would stop
  every queue to save a reinstall. The in-code table plus the doctor warning
  keeps it running and says what to do.

## Consequences

- Every module that names a `claude` flag moves behind the interface. The first
  pull request is large and mechanical, and the argv pin is its safety net.
- The snapshot schema version changes, so a supervisor restart discards the old
  snapshot's throttle state as ADR-0007 allows.
- A worker run through `sudo -n -u <user>` is stopped as that user too. The recorded pid is
  `sudo`'s, the leader of the worker's process group: the supervisor's own `killpg`
  reaches `sudo`, but the command is the other user's and only that user can signal it, so
  a kill that ends `sudo` alone would record the run as finished, and free the slot, with
  the worker still running. After the supervisor's escalation (a cap or silence kill of an
  owned or an adopted worker, and the duration cap of a parked one) the recorded group is
  asked, as that user, whether a member is left (`sudo -n -u <user> kill -0 -- -<pgid>`),
  killed as that user if so (`kill -s KILL`), and asked again. Nothing else is signalled,
  and a `sudo` that refuses, a timeout, or a group that survives is a `TerminateFailed`
  (the task stays held), never a quiet fall back. This rests on the command staying in the
  process group of the `sudo` wrapper, whose pid is the one recorded: with `sudo-rs` 0.2.13 the
  wrapper and the command share group and session, and the supervisor's SIGKILL of the group
  reaches the wrapper and, for another user, not the command (which is why the kill as that
  user follows). A test starts `sudo -n -u <the supervisor> sleep`, kills the wrapper alone
  and checks, as the user, that the group still has a member and that a kill as the user
  ends it, so a `sudo` that moved the command to a group of its own fails it. The
  silent-orphan reaper does not know a worker's user and still stops only the `sudo` wrapper
  of such a worker; it reports the kill unconfirmed while the worker lives. An adopted
  worker that survives its SIGKILL is likewise a `TerminateFailed` (parked `possibly_hung`),
  not a logged line followed by a run recorded as failed. `CTR_AGY_TEST_USER` runs the real
  thing in a live test.
  **This needs `sudo` to let the supervisor's user run `kill` (and `sh`, for the questions
  it asks of the user's files) as that user.** A rule that lists commands and lacks `kill`
  makes every cap kill a `TerminateFailed`; the doctor's `account_sudo` check runs `kill -l`
  and `sh` as each account's user and names the command that is refused. The sudoers
  snippet the doctor recommends, `NOPASSWD: ALL`, has it.
- A state written for a worker of another backend carries `backend:`, which a
  runner from before this change refuses (its schema is strict). **Rolling back
  below this version needs every non-`claude` state cleared first**: remove the
  `backend:` line of each state file, or the file itself for a task not worth
  keeping. A `claude`-only queue never writes the key and rolls back unchanged.
- An `agy` account is a Linux user of its own, with its own `HOME`, login, git
  identity and push credentials, which the operator creates (the runner creates no
  user). Its tasks work in a clone that user owns, which means the queue's pre-dispatch
  hook makes a clone, not a worktree, for them. The runbook says how.
- Skills written for Claude Code, and the sidecar protocol they carry, run in
  another harness. Which skills work there is the skill author's concern; the
  live test covers loading only.
- A pool's five-hour limit "depends on global demand", so a lane can throttle
  with no work of ours behind it. That is the existing `NO_READING` and throttle
  behaviour.
- Usage of a model through `agy` is measured in `agy` quota, not in the
  Anthropic subscription: the two quotas are independent, which is the point of
  routing between them.
- Open: quota exhaustion, authentication expiry and rate-limit shapes of the
  `agy` stream are unobserved. The parser counts anything it does not know, and a
  fixture is added when one is seen.

## Reversibility

Medium. Removing `backends/` and calling the old code from the dispatcher
restores the previous behaviour, since the `claude` backend wraps unchanged
logic and an account with no `backend` key was always `claude`. The snapshot
schema bump is the one-way part, and ADR-0007 already treats the snapshot as
disposable. `Task.needs_capabilities` and `[[accounts]].backend` are optional keys that older
files do not carry.

## Amendment (2026-12-18) — `agy` honours `allowed_tools` through an operator table

**What happened.** In the live nlmixr2lib queue on 2026-12-18, 9,882 of 9,883 tasks set
`allowed_tools: [Read, Edit, Write, Bash, Grep, Glob, WebFetch, AskUserQuestion]`.
`agy` refused every one (`unsupported_task_field`), so the two `agy` pool accounts
took nothing. The field cannot simply be dropped: for a `claude` worker the bare
`Bash` grants every shell command, and that queue's last 60 runs made 3,062 `Bash` calls,
mostly `cat`, `grep`, `sed`, `python3`, `curl`, `pdftoppm` and `timeout`, outside
the runner's own `Bash(git *)`, `Rscript`, `R` and `make`. The user decided that
`agy` honours the field, through a table the operator controls, and that a name
outside the table is still refused.

**Change.**

- `[backends.agy].claude_tools` maps each Claude Code tool name to the `agy` tools
  that do the same job. Defaults ship for the eight names above:
  `Read` (`read_file`, `view_file`, `list_dir`), `Grep` (`grep_search`), `Glob`
  (`find_by_name`, `list_dir`), `Edit` (`edit_file`, `replace_file_content`,
  `multi_replace_file_content`, `sed_file`), `Write` (`write_file`), `Bash`
  (`run_command`, `command_status`), and `WebFetch` and `AskUserQuestion` to
  nothing. An operator's row adds to or replaces a default. A row that names a
  tool outside `guard_allowed_tools` is refused when the settings load, since the
  guard would deny it. The default rows are not checked then, so a narrowed guard
  still loads; instead a task listing a name whose tools the guard lets none of
  through is refused (`unsupported_task_field`, naming it), since its worker would be
  denied every call it made with it.
- An empty row is the operator's explicit statement that the tool is not
  available on `agy`. `WebFetch` is empty because `agy`'s `read_url_content` needs a
  `read_url(<domain>)` grant per domain, `agy`'s own guidance advises against a
  wildcard there, and the guard has no rules for its arguments; a worker with
  `Bash` can still fetch with `curl`, which the guard and `git-guard.sh` judge.
  `AskUserQuestion` has no meaning in a headless run, for `claude` either.
- `check_task` refuses only a name with no row (`unsupported_task_field`, naming
  it). It now takes the settings (`Backend.check_task(task, settings)`), since the
  table is the backend's settings.
- **Same meaning as Claude's `--allowedTools`: grants are added, never subtracted.**
  The task's names add their grants to the worker's own. An `agy` tool that a headless
  worker needs a `permissions.allow` rule for gets one: `run_command` gets
  `command(*)`, which grants any command (checked against `agy` 1.5.29: `python3`
  ran under `command(*)` and was refused under `command(git)` alone). The file and
  search tools need no rule under `--mode accept-edits`. The rules go into that
  dispatch's `--settings` after `allow_commands`. **A task's grants add to
  `allow_commands` and never narrow it**, which is Claude's meaning, and so a
  per-task guard root is not needed.
- **The guard is unchanged and still bounds everything.** Its config is per
  account (`.agents/guard.json` in the hook root), and its allow list already
  holds every mapped tool, so a task's grants need no root of their own and no
  rebuild. Every command still goes through the guard and the operator's
  `git-guard.sh`: `git rebase` stays denied under `command(*)` (a unit test, and a
  live test as the worker's user).

**Cost.** A task that lists `Bash` runs any command on `agy`, as it does on
`claude`. The barrier is unchanged: the worker's own Linux user, and the guard's
protected paths and git rules.

**Reversibility.** Setting every default row to `[]`
(`[backends.agy.claude_tools] Bash = []` and so on) grants nothing beyond
`allow_commands`. A runner from before this change refuses such tasks again.

## Amendment (2026-12-18) — a provider's refusal sends the task elsewhere

**What happened.** In the live nlmixr2lib queue on 2026-12-18, a task's every attempt on
the `agy` account `agy.3p` (`claude-opus-5-5` through `agy`) ended with the result error
"agent executor error: generating and executing: A response attempt was blocked by
content safety filters" and `"retryable":false` in `AGY_ERROR`. The first attempt was
blocked on the first response, before any tool call, so the prompt itself set the filter
off. The runner treated each as an ordinary failure: it resumed the blocked conversation
on the same account and spent the circuit breaker on it, and the task never reached
the `claude` accounts or the other `agy` pool of its tier.

**Change.**

- **The backend names the refusal.** `agy`'s stream parser sets
  `ResultEvent.provider_refusal` to the result's `error` when an `ERROR` result names
  the content safety filter. The match is `agy`'s output format, so it lives in that
  backend; a backend that sets nothing is unchanged. A run that dies before its result
  line is an ordinary failure.
- **The run is recorded, not counted.** The dispatcher records it with `stop_reason`
  `provider_refused`, naming the backend, the account's quota pool and the model. The
  circuit breaker's count of trailing failures passes over such a run: it neither
  counts nor resets. `attempts` still goes up, since it numbers the attempt's logs.
  The task goes back to `pending` with every session field cleared, so no account
  resumes the blocked conversation and no session affinity pulls the task back.
- **The state records it.** `TaskState.provider_refusals` lists each refusal:
  `backend`, `pool`, `model`, `refused_at` and `error`. The field is written only when
  it is not empty, so the state stays at `schema_version` 3 (as `workspace` was added
  under ADR-0046): a runner from before this change reads every state but one that
  records a refusal.
- **Routing skips what was refused.** An (account, tier row) whose backend, the
  account's quota pool and the row's model a refusal names is refused as
  `provider_refused`, in the selector, the dispatch backstop and force-dispatch
  alike. Another pool of the same backend, or another backend, still serves the row.
  When no account the task can reach is left, it is deferred with `no backend can serve
  this task:` and each refusal named, as for any account that may not take it, and the
  selector releases it once some account may. A task pinned to a refusing account, or
  asking for one model that only refusing accounts serve, is deferred the same way.
- **The operator clears it.** `queue forget-refusals <task_id>` forgets a task's
  refusals, for a prompt that has changed or a provider worth trying again.

**Key.** A refusal names the backend, the quota pool and the model, not the account or
the effort: every account on one pool goes through the same provider and its filter,
and the effort does not change the prompt.

**Reversibility.** A runner from before this change refuses a state that records a
refusal (its strict schema does not know the field); `queue forget-refusals` on every
such task first makes the states readable to it again.

## Amendment (2026-12-18) — the runner restores group read and write on an `agy` worker's files

**What happened.** `agy`'s file tool makes files with mode `0644`. In a directory with
a default ACL the umask is not applied, but the mode a call asks for still caps the new
file's ACL mask, so every report the worker wrote on the live queue had `mask::r--`, and
the operator could not write it although the default ACL named them `rwx`. Sidecar
requests written through a temporary file and renamed into place were `0600`, so their
mask was `---` and the runner could not even read the question. The doctor's
`agy_access` check, which proves the default ACLs and directories right, cannot see the
mode a tool asks for.

**Change.**

- A backend member, `repair_after_run(task_id, queue_dir, linux_user, settings,
  started_at)`, is
  called from the one place every recorded worker run goes through (the dispatcher's
  `_after_run`): an owned worker, a run an agent made on a lease, a lease a restarted
  supervisor followed, a worker adopted after a restart, and one that finished in the gap,
  which is how reconcile records a run from its log. `claude` repairs nothing.
- For `agy`, it runs one `find -P <root> -user <worker> ...` per root, as the worker's
  user, over each `[backends.agy].write_roots` directory and the task's sidecar
  directory: `chmod g+rw` on each regular file the worker owns that lacks group read or
  write, `chmod g+rwx` on each such directory. Links are not followed and the operator's files are not
  touched; the paths are arguments, never part of a shell line, and must be absolute
  (the settings refuse a relative `write_roots` entry, so none can read as an option).
  Each `find` touches only what changed status from a minute before the run's start
  (`-newerct @<epoch>`), so it walks the tree but changes only what the run could have
  made; the doctor's full scan is the catch-all. All the roots share one 60 s deadline;
  a root it does not reach is a warning.
- The repair runs in the thread that records the run, which for an adopted worker or
  one recorded from its log is the supervisor's own. It is not moved off that thread:
  its result is only logged, but a thread per run would need its own lifetime and
  shutdown handling, and with the ctime floor the cost is a walk of the shared
  directories, bounded at 60 s.
- Group read and write reach every member of a file's owning group where the file has
  no ACL of its own. The owning group of each `write_roots` directory must therefore hold only
  the operator and the worker, or the directory must not be setgid; `agy_access` warns
  about a setgid one whose group holds anyone else, and fails a `write_roots` entry that
  is a symbolic link, which the repair does not follow.
- A failure (a `sudo` that refuses or times out, a `find` or `chmod` that fails, or any
  error in the backend) is logged as a WARNING and never changes the run's outcome.
- `agy_access` warns about worker-owned files under those directories that the operator
  cannot both read and write by the ACL or mode they have now, with a count, up to three names and the
  `find` to run by hand (the same command the runner runs, without the time floor); it
  looks at up to 20000 files per directory and says when it stopped.

**Reversibility.** Returning `[]` from `repair_after_run` stops the repair; files it
repaired keep group read and write, which the default ACL had meant them to have.
