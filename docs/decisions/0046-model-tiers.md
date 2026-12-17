# ADR-0046: A task asks for a model tier; the queue maps each tier to a model per backend

- **Date:** 2026-12-17
- **Status:** proposed
- **Related:** ADR-0010 (effort levels are TOML-driven), ADR-0045 (pluggable
  backends, quota pools, routing and typed refusals), ADR-0047 (workloads carry the
  tier and the data rules), ADR-0048 (agents on other hosts serve tiers too)

## Context

A task names one model (`Task.model`, default `claude-opus-5-5`) and one effort.
ADR-0045 lets an `agy` account serve a task that names a Claude model, but a model
name still decides which pool and which provider can take the task. Every task in
the nlmixr2lib queue names `claude-opus-5-5` or `claude-sonnet-5-5` (9,811 and 72
of 9,884 on 2026-12-17), so the Gemini pool of an `agy` login can take none of
them, however idle it is. Each new service makes this worse: a task would have to
be rewritten to use it.

The operator asked for the opposite: a task says what level of model it needs, and
the runner may use any model of that level on any service, so that a service added
later works by adding rows, not by editing tasks.

### The models available on 2026-12-17

From `agy models`, the `claude` accounts, and the two on-premises vLLM servers
(`/v1/models`; each is an NVIDIA DGX Spark with 128 GB of memory shared by the
system and the model). Scores are the Artificial Analysis Intelligence Index as
aggregator sites reported it in December 2026. Sources disagree by a few points
and across index versions; they are a starting point for the mapping, not its
justification.

| Model | Served by | Index (approx.) |
|---|---|---|
| Claude Fable 5.2 (Mythos 5.2 is the same model with fewer guardrails, for verified organisations) | `claude` | 65 |
| Gemini 4 Neon | `agy` (gemini pool) | 61 |
| Gemini 4 Carbon | `agy` (gemini pool) | 60 |
| Claude Opus 5.5 | `claude`, `agy` (3p pool) | 59 |
| Claude Sonnet 5.5 | `claude`, `agy` (3p pool) | 55 |
| Gemini 4 Hydrogen | `agy` (gemini pool) | 51 at `high`, 54 at `xhigh` |
| Gemini 4 Argon | `agy`, only inside the "Orchestrator" agent modes | 50 |
| Claude Haiku 5.5 | `claude` | 36 |
| gpt-oss-120b | vLLM on marie | about 24 |
| Qwen3-30B-A3B | vLLM on irene | about 9 |

Larger open-weight models that score closer to Haiku do not fit one Spark at
4 bits: DeepSeek V4.1 Flash (284B parameters, about 150 GB) and GLM-5.3 Flash
(320B, about 170 GB). Amazon Ergo (1.1T parameters, 626 GB as MXFP4) does not fit
two. Qwen4-35B-A3B (about 25) fits in about 36 GB at 8 bits.

## Decision

### 1. Tiers are queue configuration, and a tier row is a (model, effort) pair

A **tier** is a name the queue defines. Each tier lists, per backend, the
(model, effort) pairs that give work of that level. The runner ships no tier
table: which model is "as good as" another for a queue's work is the operator's
judgement, and the operator's to change when a model is released or measured.

```toml
[model_tiers.top]
claude = [{ model = "claude-fable-5-2" }]

[model_tiers.strong]
claude = [{ model = "claude-opus-5-5" }]
agy    = [{ model = "claude-opus-5-5" },
          { model = "gemini-4-neon" },
          { model = "gemini-4-carbon" }]

[model_tiers.standard]
claude = [{ model = "claude-sonnet-5-5" }]
agy    = [{ model = "claude-sonnet-5-5" },
          { model = "gemini-4-hydrogen", effort = { high = "xhigh" } }]

[model_tiers.light]
claude = [{ model = "claude-haiku-5-5" }]

[model_tiers.local]
openai = [{ model = "openai/gpt-oss-120b" }]
```

- **Effort is part of the row.** `effort = { high = "xhigh" }` says that a task
  asking for this tier at `high` gets Hydrogen at `xhigh`, which is what makes
  Hydrogen comparable to Sonnet. A row without a map passes the task's effort
  through. The backend still validates the result (ADR-0045 §5): an effort the
  model does not serve is `effort_unsupported`, never a silent downgrade.
- **The pool comes from the model**, as ADR-0045 §5 already resolves it, so a
  tier row needs no pool.
- **Tier names are neutral.** No tier is named after a vendor's model family, so
  adding a provider adds rows and renames nothing.
- **Orchestrator modes are not rows.** `agy`'s Orchestrators are multi-step agent
  modes, not models; a tier promises one model's behaviour.
- **A gated model is opt-in per task.** Mythos is Fable with fewer guardrails for
  biology and security work. It goes in its own tier (for example
  `[model_tiers.top-unrestricted]`), so a task reaches it only by asking for that
  tier, never by being routed there for capacity.

### 2. A task names a tier, or pins a model

`Task.tier` names a tier; `Task.model` stays and pins one model. A task with both
is refused when it loads. A task with neither gets the queue's default tier
(`[queue].default_tier`); with no default tier, today's default model applies, so
existing tasks and queues behave as now.

Eligibility (ADR-0045 §7) becomes: an account is eligible for a tiered task when
its backend has a row in the tier whose model it serves and whose (mapped) effort
it accepts, and when the task's data rules allow the account's provider
(ADR-0047). Availability and `backend_order` then decide as now. The dispatch log
and the run record name the tier and the (model, effort) that ran, so the record
says what produced a result, not only what was asked for.

A refusal names the tier: `tier_unserved` when no account has a row, with each
backend's typed reason per row. A tier name the configuration does not define is
an error when the task loads.

### 3. Tier membership is measured on the queue's own work

The index scores rank models on general benchmarks. Whether Gemini 4 Neon does
nlmixr2lib extraction as well as Opus 5.5 is a separate question, and the one the
tier table asserts. A tier row enters the configuration after a **calibration
run**: the same sample of tasks (30 papers for extraction) on the tier's existing
model and on the candidate, with each result scored against an accepted one (for
extraction, the merged model file). The runner records the tier, model and effort
of every run (above), so a calibration is a filter over run records plus a
scorer; the scorer is the workload's (ADR-0047). A row added without a
calibration is the operator's explicit choice, as `effort_map` is in ADR-0045.

### 4. The on-premises servers are a backend

marie and irene serve an OpenAI-compatible API and run no agent of their own. A
backend for them (`openai`, ADR-0045's interface) drives an agent harness against
the endpoint, so tier `local` can take tasks. Its use is bounded by its context
(64k on marie, 40k on irene) and its level; the first workloads for it are small
steps such as triage and table checks, not whole extractions. On the current
hardware the most useful change is serving Qwen4-35B-A3B on irene, which scores
about as well as gpt-oss-120b in a third of the memory. The two Sparks can also be
linked (each has a ConnectX-7 port for a two-unit cluster) to serve one model of
up to about 250 GB, such as DeepSeek V4.1 Flash or GLM-5.3 Flash, at the cost of
having one server instead of two. Which of these to run is a hardware decision
outside the runner; the runner only needs the endpoint and its tier row.

## Consequences

- A queue can use the Gemini pool, and any later service, without editing tasks:
  once `standard` has a Hydrogen row, every `standard` task is eligible for it.
- The tier table is a claim about quality that the runner cannot check; the
  calibration run is how the operator checks it, and the run records are what it
  reads.
- `[effort_levels]` (ADR-0010) still validates a pinned `claude` model. For a
  tiered task the tier rows and each backend's `resolve_model` replace it.
- Routing to more providers means more places a task's inputs go. Tiers make that
  routing automatic, so the data rules of ADR-0047 must land before or with them.

## Alternatives considered

- **Keep model names and add aliases.** An alias maps one name to one model; it
  cannot offer a choice of models across services, which is the point.
- **Ship a built-in tier table.** It would be wrong for some queue as soon as it
  shipped, and the runner would have to release to fix a ranking.
- **Rank by a live benchmark feed.** The general indexes disagree with each other
  and measure other work; the queue's own calibration is the better evidence.

## Rollout

1. `[model_tiers.*]`, `Task.tier`, `[queue].default_tier`, eligibility and the
   run record's tier fields, with the data rules of ADR-0047 §4.
2. The `openai` backend for on-premises endpoints.
3. A calibration command over run records, once ADR-0047's scorers exist.
