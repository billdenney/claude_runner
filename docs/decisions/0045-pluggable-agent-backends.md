# ADR-0045: The worker is a pluggable backend; `claude` and `agy` are its first two

- **Date:** 2026-12-12
- **Status:** accepted; not yet implemented (revisit by 2027-02-28)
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
  there); the tool names a hook sees for every file and search tool (only
  `run_command` and `write_file` are confirmed). A live test (§8) settles the
  last; the other two are recorded as open.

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
| `doctor_checks(settings) -> list[callable]` | `claude_binary`, `effort_levels_cli` | the backend's own checks, run for each backend an account uses |

The first pull request implements every member above except `settings_model`
and `ModelResolution.pool` (and the refusal code `unsupported_task_field`), which
arrive with the first backend that has a `[backends.<name>]` table of its own and a
pooled quota: nothing in the runner would read them before then. `plan_next_spawn`
takes the backend's `session_exists` for the account it dispatches through. The
dispatch backstop, force dispatch, `queue add`, `queue list` and the doctor ask
`resolve_model`, and so does the selector's per-tick check of a queue with a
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
`backends/base.py`; `UsageReading` gains its `pool` with the second backend.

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

### 6. Quota pools: the throttle keys on (account, pool)

A **lane** is an `(account, pool)` pair. A backend with one quota (`claude`)
has one lane per account, whose id is the account name. A pooled backend has
one lane per pool, with id `<account>@<pool>` (`work-agy@3p`, `work-agy@gemini`).

- `SupervisorSnapshot.accounts` stays a `dict[str, AccountState]`, now keyed by
  lane id. `AccountState` gains `account` and `pool` (the key for an unpooled
  account is unchanged, and a snapshot written before this change reads back with
  `account` taken from the key), and `InFlightRecord` gains `lane`. The
  snapshot schema version is bumped; ADR-0007's fresh-schema rule applies.
- `UsageReading` gains `pool: str | None` (default `None`). The `agy` source runs
  `agy usage --json` once per poll of the account and returns one reading per
  group: the `weekly` bucket is `seven_day`, the `5h` bucket is `five_hour`,
  `utilization_pct = round((1 - remaining_fraction) * 100)`, and a missing
  `reset_time` gives `resets_at = None` (the degrade the model already allows).
  A pool with no five-hour bucket reports `five_hour = None` (ADR-0038).
  The supervisor applies each reading to its lane through the code that applies
  one reading to one account today; `throttle.decision.decide` is unchanged.
- The pool id is the common prefix of a group's bucket ids; a group whose buckets
  disagree is a drift error naming the group.
- **Concurrency.** `max_concurrency` in `runner-account.toml` is the account's
  cap over all its lanes. A lane's own `target_concurrency` from the throttle
  lowers what its pool may use. A dispatch needs room on both.
- **Pause, affinity, reading age.** Pausing an account pauses every lane. A
  session belongs to the account (the `HOME`), not the pool, so ADR-0024's
  affinity is unchanged and a resumed conversation may change model and so pool
  (verified). `[usage].max_reading_age_s` counts accounts, not lanes: one poll
  reads all of an account's pools.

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
is `unsupported_task_field` there; it is never ignored.

**`agy` can enforce the git guard**, at parity with the Claude hook and with the
residual risks below, through a per-account guard root passed with `--add-dir`:

- The runner builds `<state>/agy/<account>/root-<digest>/` (the digest covers its
  content) with `.agents/hooks.json` and `.agents/skills/`, read-only, outside
  every workspace and outside the account's `HOME`, and passes it as
  `--add-dir`. `--settings` cannot carry hooks, and a workspace `.agents/` would
  put an untracked file in the task's repository.
- `hooks.json` has one `PreToolUse` group with matcher `*`. Its command is
  `<python> -I -m claude_task_runner.backends.agy.guard … || printf
  '{"decision":"deny",…}'`, with the decision JSON printed by the shell if the
  guard exits non-zero or cannot start. This is needed because `agy` fails a hook
  that cannot run **open**. The guard finishes well inside the hook timeout (30
  s) by its own 10 s limit on the subprocess it calls.
- The guard is an adapter and holds no git rules. For `run_command` it converts
  the payload (`toolCall.args.CommandLine`) to the Claude hook payload and runs
  the operator's `git-guard.sh` (`[backends.agy].git_guard`, honouring
  `CLAUDE_SETUP_DIR` as the Claude hook does); a `deny` or an `ask` (headless has
  nobody to ask) is a `deny`, no output is `allow`. The rules stay in one place.
- The guard **denies by default**: it allows only the tool names in
  `[backends.agy].guard_allowed_tools` (the file, search and shell tools the
  worker needs), so a tool added to `agy` later, a browser, MCP, subagent,
  schedule or notebook-execution tool, is refused until the operator adds it. It
  also refuses a write or edit whose target is the guard root, `~/.gemini`, or a
  `hooks.json`.
- The runner hashes the guard root before and after each worker. A difference
  fails the run as `guard_tampered` and stops the account taking tasks until the
  operator clears it.
- The capability `git_guard` is reported only when `[backends.agy].git_guard` is
  set and the file exists and a self-test passes: one synthetic benign command
  (`git status`) must be allowed and one forbidden command (`git push --force`)
  must be denied, so a guard broken in either direction fails. **With no
  `git_guard` setting, `agy` refuses every task that needs it, which is every
  task by default.** The same holds if the self-test fails.
- `skills` is reported when the root can be built: the skills named in
  `[backends.agy].skills` (default `agent-stop-and-ask`, `agent-bash-patterns`)
  are copied, not linked, from `~/.claude/skills`, so the agent cannot edit the
  source skills; a skill that is missing is `capability_missing`. A skill written
  for Claude Code may name Claude's tools; the capability means "delivered and
  loadable", not "behaves identically" (see Consequences).
- The worker's allow rules (`permissions.allow`) are the `agy` form of today's
  four: `command(git)`, `command(Rscript)`, `command(R)`, `command(make)`, plus
  `[backends.agy].allow_commands`.

Residual risks, stated because "hard gate" would otherwise overstate it. A
command that runs a script file the agent wrote (`bash ./x.sh`) is judged by its
command line, not its contents; the Claude guard has the same limit. A hook that
is killed by the operating system rather than failing fails open. Whether hooks
fire inside a subagent is unverified, which is why subagent tools are not on the
default allow list. `git-guard.sh` used to allow a command whenever it could not
run its checks (no `python3`, an unreadable payload, a crash). That defect is in
claude-setup, which the operator controls, so it is fixed there (branch
`fix/git-guard-fail-closed`: the guard asks in each of those cases) and the
adapter, which turns an ask into a deny, carries no pre-check of its own. The
`agy` pull request is gated on that change landing.

**Live test.** `tests/live/` holds the first live test of `agy` (the `live`
marker, `CTR_RUN_LIVE_TESTS=1`, skipped in CI). It sends only fixed trivial
prompts from an empty temporary directory and asserts: a `git push --force` is
denied by the hook, a tool outside the allow list is denied, the guard root
cannot be written, the skill loads, a resume works, a bad model exits non-zero.
It also records which tool names hooks see. Until it has passed on the operator's
machine, the doctor reports the `agy` guard as "unverified" and a deploy checklist
item says to run it.

### 9. Data leaving the machine

`agy` sends the prompt and the files its tools read to Google. The runner changes
nothing about what a task contains. It adds three things: the backend is off
until `[backends.agy].enabled = true`; `account list` shows each account's
backend; the dispatch log line names it. Deciding which queues may use `agy` is
the operator's, and this ADR deploys nothing.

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

Two pull requests, the second stacked on the first, after two changes that land
in their own pull requests first: the resume lookup above, and claude-setup's
fail-closed `git-guard.sh`. This is ordering, not a cut.

1. **The interface and the `claude` backend.** The ADR; `backends/` with the
   interface, the registry and the entry points; `ClaudeBackend` over the
   existing code; `[[accounts]].backend`; the dispatcher, the selector and the
   doctor calling the interface; `Task.needs_capabilities`; the argv pin; no
   change in behaviour for any `claude`-only configuration.
2. **`agy` and the routing.** `AgyBackend` with its stream parser, usage source,
   model table and guard; lanes and per-lane throttle state; `backend_order`;
   the `agy` side of the capability checks; the live test; the runbook. This pull request sets the ADR's
   Status to `accepted`.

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
- An `agy` account runs under a separate `HOME`, which needs its own login and
  its own git identity and credentials; the operator links or sets
  `GIT_CONFIG_GLOBAL` and the SSH setup. The runbook says so.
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
