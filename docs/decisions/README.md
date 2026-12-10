# Architecture Decision Records (ADRs)

Append-only log of architectural decisions. Each decision has its own
numbered file. ADRs are never edited after acceptance, except to mark
`Status: superseded by ADR-NNNN` when a later ADR replaces them.

## Index

| # | Title | Status | Date |
|---|-------|--------|------|
| 0001 | Full rewrite vs. wrap third-party claude-runner | accepted | 2026-05-03 |
| 0002 | Long-running supervisor + cron/systemd watchdog | accepted | 2026-05-03 |
| 0003 | Pip-installable sibling repo location | accepted | 2026-05-03 |
| 0004 | Three-band throttle (70/90) with EMA prediction | accepted | 2026-05-03 |
| 0005 | Try `claude --resume`, fall back to fresh restart | accepted | 2026-05-03 |
| 0006 | Pause weekly at threshold + end-of-week push | accepted | 2026-05-03 |
| 0007 | Fresh schema; no migration of old runner data | accepted | 2026-05-03 |
| 0008 | Use pexpect, not raw pty + subprocess | accepted | 2026-05-03 |
| 0009 | Inject Clock protocol everywhere (testability) | accepted | 2026-05-03 |
| 0010 | Effort levels are TOML-driven per model | accepted | 2026-05-03 |
| 0011 | EMA-driven concurrency tuning (re-enabled) | deprecated | 2026-05-03 |
| 0012 | Extensible failure classifier via TOML patterns | accepted | 2026-05-03 |
| 0013 | Pre/post-dispatch shell hooks (replaces built-in worktree mgmt) | accepted | 2026-05-03 |
| 0014 | Every cutoff is a TOML setting | accepted | 2026-05-03 |
| 0015 | Time-of-day band modulation + nighttime-biased EOW push | superseded by ADR-0022 | 2026-05-13 |
| 0016 | Dynamic weekly pacing curve anchored to OAuth reset | superseded by ADR-0022 | 2026-05-13 |
| 0017 | Cleanup after the superseded `claude_runner` audit | accepted | 2026-05-13 |
| 0018 | Inject TERM and PATH into the generated systemd-user unit | accepted | 2026-05-14 |
| 0019 | Pre-init `.claude.json` before every claude spawn | accepted | 2026-05-18 |
| 0020 | Gate `completed` status on at least one observable output artifact | proposed | 2026-05-21 |
| 0021 | Per-account long-lived OAuth token via `claude setup-token` | proposed | 2026-05-23 |
| 0022 | `[dispatch_pct.*]` variant-C trace-following, replacing `[throttle.*]` | accepted | 2026-05-27 |
| 0023 | `[queue].working_dir_template` for `queue add` | proposed | 2026-05-29 |
| 0024 | Multi-account session affinity | proposed | 2026-05-29 |
| 0025 | Restart-survivable workers (worker adoption) | accepted | 2026-06-13 |
| 0026 | Honor the pre-dispatch hook's exit-1 deferral contract (`deferred` status) | proposed | 2026-06-21 |
| 0027 | Sidecar re-file loop guard | accepted | 2026-06-28 |
| 0028 | Corrupt-state-file quarantine | accepted | 2026-06-29 |
| 0029 | Release the in-flight slot on a pre-dispatch deferral | accepted | 2026-07-08 |
| 0030 | Mechanical readiness gates (`Task.requires`) | accepted | 2026-07-08 |
| 0031 | Sidecar openness is accounted per QUESTION, not per file | accepted | 2026-08-20 |
| 0032 | A committed-but-unpushed branch is not `completed` | accepted | 2026-08-20 |
| 0033 | A terminal close writes its own dispatch gate | accepted | 2026-09-04 |
| 0034 | Reclaim the worktrees of finished tasks | accepted | 2026-09-25 |
| 0035 | Per-account caps are the only concurrency limit by default | accepted | 2026-10-15 |
| 0036 | A `depends_on` id that names no task is a loud hold, not a wait | accepted | 2026-10-23 |
| 0037 | A silent worker meets its time caps on a tick, and a future mtime is no sign of life | accepted | 2026-10-30 |
| 0038 | A usage reading may have no 5-hour window | accepted | 2026-11-05 |
| 0039 | The TTY usage capture reads the plan login, from the rendered screen | accepted | 2026-11-05 |
| 0040 | The TTY capture waits for the complete `/usage` panel, which may have no 5-hour window | accepted | 2026-11-05 |
| 0041 | `early_pct = 0` confines an account to an end-of-week window | accepted | 2026-11-10 |
| 0042 | Tasks the pre-dispatch hook turns back no longer starve ready work | accepted | 2026-12-07 |
| 0043 | The runner takes the queue's register lock to append to the block-list | accepted | 2026-12-10 |
| 0044 | A triage step answers the sidecar questions the queue's written policies settle | proposed | 2026-12-10 |

## Template

```markdown
# ADR-NNNN: <short title>

- **Date:** YYYY-MM-DD
- **Status:** proposed | accepted | superseded by ADR-NNNN | deprecated

## Context

What problem prompted this decision? What constraints applied?

## Decision

What was decided?

## Alternatives considered

What was rejected and why?

## Consequences

What follows from this — positive, negative, neutral?

## Reversibility

How hard would it be to undo? (low / medium / high)
```

To add an ADR, copy the template above into the next-numbered
`docs/decisions/NNNN-<slug>.md`, fill it in, and add a row to the index.
