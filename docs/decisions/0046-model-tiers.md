# ADR-0046: A task asks for a model tier; the queue maps each tier to a model per backend

- **Date:** 2026-12-17
- **Status:** proposed (revisit by 2027-03-31)
- **Related:** ADR-0005 (resume), ADR-0010 (effort levels are TOML-driven),
  ADR-0024 (session affinity), ADR-0038 (a reading may have no five-hour window),
  ADR-0045 (pluggable backends: §5 models and pools, §6 one account per pool, §7
  routing and typed refusals), ADR-0047 (workloads and data rules), ADR-0048
  (agents)

## Context

A task names one model (`Task.model`, default `claude-opus-5-5`, written into
every task by `queue add`) and one effort. ADR-0045 lets an `agy` account serve a
task that names a Claude model, but the model name still decides which quota pool
can take the task. On 2026-12-17, 9,811 of the 9,884 tasks in the nlmixr2lib
queue's `todo/` named `claude-opus-5-5` and 72 named `claude-sonnet-5-5`, so the
Gemini pool of an `agy` login could take none of them. Each new service would need
the tasks rewritten.

The operator's request (2026-12-17): a task says what level of model it needs, any
model of that level on any service may serve it, and a service added later works
by adding configuration, not by editing tasks.

### The models available on 2026-12-17

Sources: `agy models`; the `claude` accounts; `GET /v1/models` on the two
on-premises vLLM servers (marie and irene, each an NVIDIA DGX Spark with 128 GB of
memory shared by the system and the model). The scores are the Artificial Analysis
Intelligence Index as aggregator sites reported it in December 2026; they disagree
by a few points and across index versions, and they rank general benchmarks, not
this queue's work. They seed the tier table; §3 is what justifies a row.

| Model | Served by | Index (approx.) |
|---|---|---|
| Claude Fable 5.2 | `claude` | 65 |
| Claude Mythos 5.2 (Fable with fewer guardrails, for verified organisations) | not configured | 65 |
| Gemini 4 Neon | `agy` (gemini pool) | 61 |
| Gemini 4 Carbon | `agy` (gemini pool) | 60 |
| Claude Opus 5.5 | `claude`, `agy` (3p pool) | 59 |
| Claude Sonnet 5.5 | `claude`, `agy` (3p pool) | 55 |
| Gemini 4 Hydrogen | `agy` (gemini pool) | 51 at `high`, 54 at `xhigh` |
| Gemini 4 Argon | `agy`, only inside its "Orchestrator" agent modes | 50 |
| Claude Haiku 5.5 | `claude` | 36 |
| gpt-oss-120b | vLLM on marie (64k context) | about 24 |
| Qwen3-30B-A3B | vLLM on irene (40k context) | about 9 |

## Decision

### 1. Tiers are queue configuration, and a tier row is a (backend, model, effort) entry

A **tier** is a name the queue defines. Each tier lists rows, in the operator's
order of preference; a row names a backend, a model and an optional effort map.
The runner ships no tier table: which model does a queue's work as well as another
is the operator's judgement, to change when a model is released or measured.

```toml
[model_tiers.top]
rows = [{ backend = "claude", model = "claude-fable-5-2" }]

[model_tiers.strong]
rows = [{ backend = "claude", model = "claude-opus-5-5" },
        { backend = "agy",    model = "claude-opus-5-5" },
        { backend = "agy",    model = "gemini-4-neon" },
        { backend = "agy",    model = "gemini-4-carbon" }]

[model_tiers.standard]
rows = [{ backend = "claude", model = "claude-sonnet-5-5" },
        { backend = "agy",    model = "claude-sonnet-5-5" },
        { backend = "agy",    model = "gemini-4-hydrogen", effort = { high = "xhigh" } }]

[model_tiers.light]
rows = [{ backend = "claude", model = "claude-haiku-5-5" }]

[model_tiers.local]
rows = [{ backend = "openai", model = "openai/gpt-oss-120b" }]
```

- **Effort is part of the row.** `effort = { high = "xhigh" }` gives a task that
  asks for this tier at `high` Hydrogen at `xhigh`, the setting at which Hydrogen
  scores level with Sonnet. A row without a map passes the task's effort through.
  The backend still validates the result (ADR-0045 §5): an effort its model does not
  serve is `effort_unsupported`, never a silent downgrade.
- **The quota pool comes from the model**, as ADR-0045 §5 resolves it, so a row
  names no pool and reaches the right pool account (ADR-0045 §6).
- **Tier names are neutral**, so adding a provider adds rows and renames nothing.
- **Agent modes are not rows.** `agy`'s Orchestrators run several models behind
  one name; a row promises one model's behaviour.
- **A gated model is opt-in per task.** Mythos would get its own tier (for example
  `top-unrestricted`), reached only by a task that names it, never by routing for
  capacity.

### 2. What a task asks for, and in what order the asks win

`Task.model` becomes optional (no default, left out of the YAML when unset, as
`needs_capabilities` is). A task's request is resolved in this order, the first
that applies winning:

1. `Task.model` with `Task.pin_model: true`: exactly that model, as today, on any
   backend that serves it.
2. `Task.tier`.
3. `Task.model` without a pin, mapped through `[queue].model_as_tier`
   (`{ "claude-opus-5-5" = "strong", "claude-sonnet-5-5" = "standard" }`): the
   tier the model stands for. This is how existing tasks reach other services
   without being edited. A model the map does not name keeps today's behaviour, an
   exact model.
4. The workload's tier (ADR-0047).
5. `[queue].default_tier`; with none, today's default model.

A tier the configuration does not define, or a model with no row and no mapping,
is not an error when the task loads, because loading a task does not read the
settings. `queue add` refuses it, and the selector parks the task `deferred` with
`tier_undefined` or `tier_unserved`, the way ADR-0010 parks an invalid effort; it
is released when the configuration changes.

### 3. Which row serves a task

Eligibility (ADR-0045 §7) is per (account, row): the account's backend is the
row's, it serves the row's model at the mapped effort, its pool is the model's,
and the task's data rules allow the account's provider (ADR-0047 §4). Among
eligible pairs:

1. `[dispatch].backend_order` groups them, as now;
2. inside a group, **row order decides first**: the earliest row with an
   available account wins, so the operator's order of preference is kept;
3. among accounts for the same row, the existing order (lowest five-hour
   utilisation, then weekly, then name) decides.

So a `strong` task goes to Opus on a native account while one is available, then
to Opus through `agy`, then to Neon, then Carbon. Reordering rows is how the
operator trades quality against throughput.

A tier may set `order = "utilisation"` in place of the default `order = "rows"`.
Step 2 is then dropped: inside a `backend_order` group every eligible account is
ranked by step 3 alone, so the least-used account takes the task, whichever row it
serves. Eligibility does not change, and each account still serves the first row
it can. This suits a tier whose rows the operator holds to be of equal quality,
where spreading the work over the quota pools matters more than a preference
among them.

### 4. A resumed session stays on the model that started it

A session is one conversation with one model. The task state records the backend,
model and effort of the run that made a session, alongside `session_account`
(ADR-0024). A resume (ADR-0005) is eligible only for that account and that
(model, effort); it never resumes a Neon session on Carbon. A task whose session
cannot be resumed there waits for that account, or starts fresh when the affinity
TTL releases it, as now. The run record names the tier asked for and the backend,
model and effort that ran.

### 5. Rows are added after a calibration run

The tier table claims that models do equal work on this queue's tasks. A
**calibration run** checks the claim: the same sample of tasks (30 papers for
extraction) on the tier's first row and on the candidate, each result scored
against an accepted one (for extraction, the merged model file), using the
workload's scorer (ADR-0047). The run records (§4) make a calibration a filter
over records plus a scorer. A row added without one is the operator's explicit
choice, as `effort_map` is in ADR-0045.

### 6. On-premises endpoints are a backend

marie and irene serve an OpenAI-compatible chat API and run no agent of their own.
A backend for such endpoints (`openai`, ADR-0045's interface) drives an agent
harness against the endpoint, so a row can name one. Their context (64k and 40k)
and level fit small steps such as triage and table checks first, not whole
extractions. Which model each server runs is a hardware choice outside the runner;
the runner needs the endpoint, its provider (`on-premises`, ADR-0047 §4) and a row.

## Consequences

- With `[queue].model_as_tier` and a few rows, the existing queue can use the
  Gemini pool and later services without any task being edited.
- A tier row is a claim the runner cannot check; the calibration run and the run
  records are how the operator checks it.
- `[effort_levels]` (ADR-0010) still validates a pinned `claude` model; for a
  tiered task the rows and each backend's `resolve_model` replace it.
- Routing across providers makes the destination of a task's inputs a per-dispatch
  decision, so the data rules of ADR-0047 §4 land before or with tiers.
- Writing `Task.model` only when set is a change to `queue add` and the task YAML;
  existing files, which all set it, read as before.

## Alternatives considered

- **Model aliases.** An alias maps one name to one model and cannot offer a choice
  across services.
- **A built-in tier table.** Wrong for some queue as soon as it shipped, and fixed
  only by a release.
- **Rank by a live benchmark feed.** The general indexes disagree and measure other
  work; the queue's calibration is the better evidence.
- **Utilisation decides among rows.** It keeps accounts evenly busy but makes the
  model a task gets arbitrary within a tier; row order keeps the operator's
  preference and lets utilisation decide only among equal choices.

## Rollout

1. `[model_tiers.*]`, `Task.tier`, `Task.pin_model`, `[queue].model_as_tier`,
   `[queue].default_tier`, the row order, the session's model in the task state,
   and the run record's fields, together with ADR-0047 §4's data rules. Then a
   tier's `order = "utilisation"` (§3).
2. The `openai` backend for on-premises endpoints.
3. A calibration command over run records, once ADR-0047's scorers exist.
