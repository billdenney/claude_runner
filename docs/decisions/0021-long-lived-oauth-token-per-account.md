# ADR-0021: Per-account long-lived OAuth token via `claude setup-token`

- **Date:** 2026-05-23
- **Status:** proposed
- **Supersedes:** none
- **Related:** ADR-0007 (fresh schema), PR 6 (ApiUsageSource), PR 8 (multi-account capture)

## Context

On 2026-05-23 the live queue's `work` account stopped dispatching at
~23:48 UTC the previous evening. Investigation found:

- `~/.claude/.credentials.json` accessToken had expired ~16h earlier.
- Direct refresh-token grant against
  `https://platform.claude.com/v1/oauth/token` returned
  `{"error":"invalid_grant", "error_description":"Refresh token not
  found or invalid"}` — same response from
  `https://api.anthropic.com/v1/oauth/token`. The refresh token was
  revoked (most likely rotated by a parallel login on another device).
- The runner's `ApiThenTtyUsageSource` swallowed the 401 and fell
  through to TTY. The TTY spawn `claude /usage` then timed out
  (waiting for the `/usage` page to render two `Resets` lines that
  never arrived — because the CLI was itself 401-ing on its first
  API call). The supervisor saw `UsageCaptureTimeout`, attributed it
  to a generic capture failure, and left the account pinned at the
  last good utilization (100% 5h) — the THROTTLED_5H state from
  before the bearer died.

Operator-visible symptom: account stuck in `throttled_5h` indefinitely
with no usage drop, no journald log naming OAuth, and no
`runner-status` cue. The operator had to do an interactive
`claude /login` to recover.

This ADR introduces two changes to make the OAuth lifecycle
robust against this specific failure (revoked refresh token), plus
visible when it inevitably reappears.

## Decision

### 1. Long-lived OAuth token file per account

Each account's `<config_dir>/oauth-token` file holds an
`sk-ant-oat01-…` long-lived token minted by `claude setup-token`:

- ~1-year lifetime.
- "Inference-only" scope — sufficient for dispatching tasks and for
  the `ApiUsageSource` `/v1/messages` probe; not for "Remote Control"
  flows (Claude Code's name for a class of interactive-only features
  the runner doesn't use).
- One-line plain text (no JSON wrapper); whitespace stripped on read.
- Permissions: operator's responsibility (the runner warns once on
  world-readable files, similar to the heuristic Claude Code uses
  for `.credentials.json`).

When the file is present:

- `ApiUsageSource` uses it instead of `.credentials.json`'s
  short-lived accessToken.
- `dispatcher.py` sets `CLAUDE_CODE_OAUTH_TOKEN=<token>` on every
  spawned `claude` subprocess for that account — the CLI honors
  this env var as the auth source (same contract documented for
  GitHub Actions).
- The supervisor's per-account source selection drops the TTY
  composite for that account: TTY cannot recover a revoked
  long-lived token either (the CLI uses the same bearer), so the
  right behavior is to surface the failure rather than mask it.

When the file is absent (single-account / pre-PR-14 deployments),
the runner falls back to `.credentials.json` parsing verbatim.

### 2. `UsageApiAuthExpired` → `ERROR_DRIFT`

PR 6 defined `UsageApiAuthExpired` as a subclass of
`UsageCaptureSpawnError` so the daemon's existing `safe_poll` would
route it correctly. In practice that routing meant "skip this tick,
state unchanged, monitor in-flight only" — which is wrong for
auth failures: no amount of retry will fix a revoked bearer.

State-machine routing change:

- Auth-expired enters `ERROR_DRIFT` (the same target state as
  parser format drift).
- `last_drift_message` is populated with the source's exception
  text (e.g. `"OAuth bearer rejected by … (HTTP 401)"`).
- One `Notify(level="error")` action fires on entry (not on every
  subsequent tick).
- `StopDispatch` action halts new work; in-flight tasks are not
  killed (architectural invariant 2).
- `oauth_auth_expired` event is emitted on every auth-expired tick
  for log correlation.

Recovery from `ERROR_DRIFT` after an auth-expired requires the same
N consecutive clean polls the parser-drift recovery uses — once the
operator's `claude setup-token` (or `claude /login`) replaces the
bearer and the next capture succeeds, the supervisor returns to
`DISPATCHING` after `settings_usage.drift_recovery_clean_polls`
clean polls.

## Consequences

- **Operator-visible failure:** the next time an OAuth bearer dies
  (long-lived or short-lived), it surfaces in `runner-status` as
  `error_drift` with a message naming OAuth, instead of looking
  like a benign throttle.
- **Recovery without daily refresh:** with long-lived tokens, the
  supervisor never refreshes — the operator runs `claude
  setup-token` once a year. No proactive-refresh watchdog needed
  for long-lived accounts.
- **Backward compatible:** when `<config_dir>/oauth-token` is absent
  the supervisor behaves exactly as PR 13.
- **Sudo path (amended):** the multi-Linux-user dispatch (PR 3) first carried
  `CLAUDE_CODE_OAUTH_TOKEN` across the sudo boundary in the `env` wrapper's arguments, as it
  carries `CLAUDE_CONFIG_DIR`. That put the token in `/proc/<pid>/cmdline` of the `sudo`
  process, which every local user can read for as long as the worker runs (hours). **A
  secret is never on a command line.** It travels on the worker's standard input:
  `sudo -n -u <user> env HOME=... CLAUDE_CONFIG_DIR=... sh -c 'IFS= read -r NAME && export
  NAME && exec "$@"' sh claude ...`, with the token written to the pipe the supervisor opens
  and closed at once. The user's own `sh` reads it and `exec`s `claude`, so the token is in the
  environment of the command, which is the user's, and in neither `sudo`'s arguments nor its
  environment. The command runs with an empty standard input. Chosen over `sudo
  --preserve-env=NAME` (which needs a sudoers `SETENV` tag, or an `env_keep`, that a rule
  listing commands does not give, and which behaves differently across `sudo` and `sudo-rs`)
  and over a file the user reads (a path and a permission to get right, and a token left on
  disk): it asks `sudo` for one more thing, `sh`, which the supervisor needs anyway. One
  builder, `config.linux_user.sudo_command`, makes every `sudo` command line. The variables that
  travel as `NAME=value` arguments of its `env` wrapper are an exact list of names (`HOME`,
  `TASK_ID`, `CLAUDE_CONFIG_DIR`: paths and an id); any other name is refused with a message
  saying a secret goes through `secrets=`, because a name does not say what a value is (a
  substring rule refused `MAX_TOKENS` and let a secret under a harmless name through). The names
  a secret is handed over under are an exact list too (the token's, and the doctor's probe's),
  since the user's `sh` exports each one before it runs the command, and a name `sh` or the
  loader reads (`PATH`, `IFS`, `ENV`, `BASH_ENV`, `CDPATH`, `PS4`, `SHELLOPTS`, `LD_*`,
  `BASH_FUNC_*`) would change what runs as that user. A backend that needs another name of
  either kind adds it to the list, in the one place. Tests cover an allowed name, a harmless
  name that is refused, a token name given as an argument, and each name a shell reads; the
  doctor's `account_sudo` check runs the hand-off as each user.
- **Limitation:** when a long-lived token is itself revoked
  (e.g. operator-initiated logout from claude.ai), the supervisor
  still requires an interactive `claude setup-token` cycle to
  recover. The token is by definition not refreshable — that's the
  trade-off of the 1-year lifetime + inference-only scope.

## Alternatives considered

- **Proactive refresh of short-lived tokens before expiry.** Would
  prevent the access-token-expiry case but not the
  refresh-token-revoked case that triggered this ADR. The
  long-lived token sidesteps both.
- **Use Anthropic Console API keys (`sk-ant-api03-…`).** These don't
  expire, but bypass the team/max subscription quota and bill
  against API credits — incompatible with the runner's
  quota-aware design.
- **Headless browser to drive the OAuth flow on every refresh.**
  Fully unattended but requires storing a persistent claude.ai
  login in a long-running browser profile on the supervisor host —
  larger security surface than a 1-year token file.
