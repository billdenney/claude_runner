# ADR-0044: A triage step answers the sidecar questions the queue's written policies settle

- **Date:** 2026-12-10
- **Status:** proposed
- **Related:** ADR-0027 (sidecar re-file loop guard), ADR-0031 (openness is
  accounted per question; `sidecar answer` refuses a partial response),
  ADR-0033 (the terminal-close gate, whose row `sidecar ack` reuses), ADR-0043
  (the block-list's register lock), ADR-0034 (the precedent for an opt-in
  supervisor pass with its own CLI and TOML table), ADR-0035 (per-account caps
  are the only concurrency limit), ADR-0010 (effort levels are TOML-driven)

## Context

A sidecar is a question a paused task asked the operator. The operator's
answers to the nlmixr2lib ingestion queue's sidecars follow written policies:
`policies/sidecar-answering-policies.md` and the files beside it, which say
"apply these without re-asking; surface only what no policy covers". Applying
them is mechanical for most questions and still took a person's time, and
leaving them to the worker that asked is worse: a worker answers for itself
with the option it recommended.

On 2026-12-10 a manual pass triaged the queue's open sidecars: 57 open, of
which 53 asked questions (96 questions in the plan files) and 4 were
zero-question notices. Three independent agents classified every question
as one of:

| class | meaning | count |
|---|---|---|
| `policy` | a specific written rule decides it | 18 |
| `verified` | a name that is a well-formed member of an existing family, which no existing canonical covers, with a register check as evidence | 17 |
| `ratify` | a name that opens a new family or concept | 41 |
| `judgment` | a modelling decision no policy covers | 20 |

The pass and its files call `verified` `name_auto` and `ratify` `name_ratify`;
this ADR uses the neutral names, because the runner serves queues that have no
naming concept.

The agents differed from the asking worker's own recommendation on **27 of the
96** questions (14 `ratify`, 7 `judgment`, 4 `policy`, 2 `verified`), mostly on
facts a grep could check: a name already registered, a precedent misdescribed,
a duplicate task. That is why the worker must not answer for itself. The
operator then ratified all 41 names and took the triage's recommended option on
all 20 judgments, and recorded no objection to the 35 answers given by rule.
But only 14 of the 53 question sidecars had every question in `policy` or
`verified`, so most sidecars still needed the operator for at least one
question.

The pass ran on two stopgap scripts in the queue repository, both marked
obsolete when the runner does the work: `_scripts/submit_sidecar_plan.py`
(answers the sidecars whose questions are all resolved, with the operator's
decisions merged in) and `_scripts/ack_notification_sidecar.py` (acknowledges
a zero-question notice without re-dispatching its task, because clearing the
sidecar otherwise makes the task eligible again, ADR-0033). The triage agents
ran as manual subagents against a brief
(`_scripts/sidecar_triage/BRIEF.md`) and wrote plan files. Nothing in the
runner recorded what had been answered by rule, or how often the rule was
right.

**What a worker can reach matters here.** `resolve_add_dirs` gives every task
worker the queue directory, and `build_argv` runs it with `--permission-mode
acceptEdits` and `Bash(git *)`, `Bash(Rscript *)`, `Bash(R *)` and `Bash(make *)`
allowed. So a resumed asking worker can write any file in the queue
directory, and the shell patterns it may run can write or execute elsewhere
(`git` takes `--output=FILE`, `--upload-pack=<cmd>`, `grep -O<cmd>`;
`cat-file` takes `--textconv` and `--filters`). User- and project-level
settings merge into its permissions as well. A triage that kept its proposals
in the queue directory, or ran its own worker with a git allow-list, would
inherit all of that.

## Decision

The runner gets a **sidecar triage step**: an independent agent answers the
open questions that the queue's written policies settle, in two modes
(propose-only, then auto-submit per class), and every answer it gives by rule
lands on a veto list that the operator reviews. A new `[sidecar_triage]`
table in the queue TOML configures it, off by default, and a new family of
`claude-task-runner sidecar` subcommands drives it. Seven rules hold
throughout:

1. **The worker that asked never answers.** The triage worker is a fresh
   agent that sees the request text and the policies, not the asking worker's
   session. The asker's `recommended` option is passed to it as an unverified
   claim to check.
2. **The runner proves a class; the worker only claims it.** A question may be
   answered by rule only if it is `policy` under a policy the queue marked
   `auto`, or `verified` by a queue-supplied validator the runner runs. The
   runner never answers a `ratify` or a `judgment` question. This is fixed in
   code and in the proposal's own data, not configured (sections 1 and 6).
3. **Whole sidecars only.** A response is written only when every outstanding
   question of the request is answered. The triage never writes a partial
   response (ADR-0031 allows one only with an explicit `--allow-partial`),
   because a task stays `awaiting_sidecar` until the last question is answered
   and a partial answer would only hide what is still open.
4. **Proposals first.** Auto-submit is per class, off until the class has
   earned it from recorded outcomes (section 6).
5. **Nothing the runner answers by rule is unreviewed, and nothing it
   answers by rule acts at once.** Every such answer is on a veto list and is
   written only after a veto window (section 7).
6. **The triage's state is out of every worker's reach and tied to its run.**
   A worker cannot write a proposal the runner would accept (section 4).
7. **Fail loud.** An unreadable policy file, an output that is not the
   expected JSON, an answer that is not one of the offered options, a
   validator that fails and a run whose snapshot changed are errors with a
   typed reason, never an empty result. "Nothing to triage" is its own,
   exit-0 outcome.

### 1. Classes, proposals, and how a class is proven

The class vocabulary is closed at four (`policy`, `verified`, `ratify`,
`judgment`). A queue with no naming concept leaves `verified` and `ratify`
empty.

The worker returns one JSON object as its final message, one entry per
outstanding question:

```json
{"task_id": "...", "sequence": 3, "qid": "q1",
 "claimed_class": "policy",
 "value": "A",
 "notes": "what the resuming worker must know; <= 600 chars",
 "policy_ids": ["branch-landing"],
 "evidence": "what it read and what it found; <= 400 chars",
 "recommended": "the asker's recommended value",
 "agrees_with_recommended": true,
 "judgment_question": null}
```

For a `judgment` question `judgment_question` carries a self-contained
question for the operator, with 2 to 4 options and the recommended one first.
The runner validates the rows before it writes anything:

- `claimed_class` is one of the four; `value` is one of the question's option
  values (a list of them for `multi_select`), or free text only where the
  question's `allow_free_text` is true;
- the rows cover exactly the questions of the batch the worker was given. A
  missing row leaves that question for the next run; an unknown or repeated
  one fails the batch.

The runner then **decides the class itself** and stores it as `class`, beside
the worker's `claimed_class`, with a list of `demotions` saying why they
differ:

- **`policy`** needs `policy_ids`, each an id in the policy index (section
  1.1). An id that is unknown or retired demotes the question to `judgment`,
  with no prepared question (the operator answers from the request itself). The
  proposal is valid, and the operator can accept it, whatever the entries'
  `auto` flags are; it is **`auto_eligible`** only if every cited entry has
  `auto="true"` and, where an entry carries an `answer` pattern, the chosen
  option's label matches it.
- **`verified`** needs the validator (section 1.2). The chosen option must have
  `proposed_names`, and the validator must pass every one of them. If there is
  no validator, or the option has no names, or a name does not pass, the
  question is demoted to `ratify`. It is `auto_eligible` when it passes.
- **`ratify`** and **`judgment`** are never `auto_eligible`.

A proposal records the SHA-256 of the request file it answered, of every cited
policy entry's text, and of the snapshot manifest (section 3). A question whose
request has changed since, or that has been answered since, is `stale` and is
not answered from the proposal.

#### 1.1 The policy index

The queue's policy files stay Markdown a person reads. A rule becomes citable
by a marker, an HTML comment on its own line above the block it governs:

```markdown
<!-- policy id="branch-landing" auto="true" answer="(?i)consolidation" -->
- **Branch landing** (standalone PR now vs fold into consolidation) -> ALWAYS fold into ...
```

- `id` (required): `[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]`, unique across all
  configured policy files, and stable. Editing a rule's text keeps its id;
  changing what it means takes a new id. An id is never reused.
- `auto` (required): `"true"` or `"false"`. Only `"true"` makes a proposal
  citing the entry `auto_eligible`. A rule is marked `true` only if applying
  it is mechanical (the option follows from the rule without weighing the
  paper); the queue decides.
- `answer` (optional): a Python regular expression searched in the label of
  every option the proposal chooses. A rule whose answer is always the same
  kind of option ("fold into the consolidation") says so, and a proposal that
  cites it but chooses something else is not `auto_eligible`.
- The entry's text is the block after the marker, up to the next blank line,
  heading or marker. Prose with no marker has no id and cannot be cited.
- `<!-- policy-retired id="..." -->` keeps a withdrawn id from being reused;
  citing it demotes the question.

The runner parses the files strictly and fails loudly, naming file and line,
on a duplicate id, a missing or unknown attribute, an invalid regular
expression, or a marker with no block after it.

#### 1.2 The validator contract

`verified` rests on a queue-supplied command, `[sidecar_triage.verified]
validator`, an argument vector run by the runner (never by the worker) with the
queue directory as its working directory and a timeout. It receives one JSON
object on standard input and writes one on standard output:

```json
{"contract": 1, "task_id": "...", "sequence": 3, "qid": "q1",
 "branch": "claude/<task_id>", "names": ["STUDY_ABC"]}
```

```json
{"contract": 1, "results": [
  {"name": "STUDY_ABC", "verdict": "pass", "family": "STUDY_", "reason": "..."}]}
```

`names` are the `proposed_names` of the chosen option (the union, for
`multi_select`), `branch` is `branch_template` filled for the task. The
validator must be deterministic and free of side effects. A queue's validator
is expected to pass a name only if it matches a registered family pattern, has
no exact hit as a new canonical on any ref it checks (the main branch, the open
consolidation branch, the task's branch), and the family exists. The runner
enforces only the contract: exit code 0, a `contract` of 1, exactly one result
per name, and `verdict` of `pass` or `fail`. A failed verdict demotes the
question to `ratify`. A non-zero exit, a timeout or output that breaks the
contract demotes it too, and is also reported as an error that makes the run
exit non-zero, so a broken validator is loud and still errs in the safe
direction. The runner runs the validator again, fresh, immediately before it
writes any auto-submitted answer (section 7), since the registers move.

### 2. What starts a run

Two triggers, one code path:

- **The operator**: `claude-task-runner sidecar triage run --queue Q`. It
  works whenever `[sidecar_triage].enabled` is true, and `--propose-only`
  forces propose-only whatever the per-class modes say.
- **The supervisor**: an opt-in pass (`periodic = false` by default, like
  `[worktree_reclaim]`), checked once per tick. It starts a run when at
  least `min_outstanding` questions (default 10) have no current proposal, or
  the oldest such question is older than `max_age_s` (default 6 h), and at
  least `interval_s` (default 1 h) have passed since the last run started. It
  never starts in drain mode, nor while a run is in flight (a run holds
  `run.lock`, an exclusive `flock` taken with no wait), nor past
  `max_runs_per_day` (default 4).

Questions that have a current proposal are not triaged again. A run that
finds nothing to triage exits 0 and says so.

### 3. How the triage worker is dispatched

A triage run is **not a queue task**. It has no `todo/` YAML, no state file
and no pre-dispatch hook, so it cannot alter `queue states` counts, readiness
gates or the task's re-dispatch loop guard (ADR-0027). Section 10 lists what
this adds to the dispatcher.

- **Fresh.** No `--resume`, `--no-session-persistence`, a new run directory
  per run. The run renders `input.json` (each outstanding question with its
  request's summary, context and options, plus the asker's recommendation) and
  a prompt: the runner's generic instructions, the class definitions and the
  output schema, then the queue's addendum (`brief_file`) and the policy
  entries.
- **Batched.** At most `batch_sidecars` sidecars (default 12) per worker, at
  most `max_parallel` workers at once (default 1), so one worker's output
  stays small and one failed batch costs one batch.
- **A snapshot, and nothing else.** The worker has no Bash. Its tools are
  `Read`, `Grep` and `Glob`, and its working directory is a fresh **snapshot
  directory** that the runner builds before the worker starts and makes
  read-only: the policy files; the batch's request files; for each configured
  repository (`[[sidecar_triage.snapshot.repos]]`) each configured `paths`
  entry as it is at each configured ref (`git show <ref>:<path>`, run by the
  runner; a `{task_id}` in a ref is filled for each task of the batch, and a
  ref that does not exist is recorded as absent, not as an error); and any
  `queue_files` globs. A `MANIFEST.json` records each ref's resolved commit.
  With `fetch = true` (the default) the runner first fetches the repository's
  remote-tracking refs, never its working tree. The names that a worker would
  have found by grepping other branches go through the validator instead.
- **Flags.** `--tools Read,Grep,Glob` plus `--restricted` and
  `--strict-mcp-config` and `--disable-slash-commands`. As the installed CLI
  documents `--restricted` (claude 2.1.318), it removes the tools that run
  commands or code unless `--tools` names them, ignores user, project and local
  settings files, and confines the file tools to the working directories. There
  is no `--permission-mode acceptEdits` and no `--settings` that allows any
  command. `--bare` is not an option: it reads no OAuth credentials. A doctor
  check that the installed CLI accepts these flags, like `effort_levels_cli`,
  is part of the implementation, and so is a live test (section 10) that a
  Bash call and a Write are refused.
- **The runner writes, the worker returns.** The worker writes nothing: the
  runner parses its final message and writes the proposals.
- **A guard on what the worker cannot reach.** Before and after each worker the
  runner hashes the snapshot tree and the policy files in the queue (the
  originals, not the copies), and checks the proposals on disk against the
  digests of section 4. Any difference **taints** the run: its output is
  discarded, nothing is proposed, a `sidecar_triage_tainted` event names the
  paths, and the command exits non-zero. With no shell and no path outside the
  snapshot, a taint means a tool restriction did not hold, which is the thing
  this guard is for.
- **Its own budget.** `model` and `effort` are settings (defaults
  `claude-opus-5-5` and `high`; the effort is checked against
  `[effort_levels]`, ADR-0010). Each worker has `max_tokens_per_worker` and
  `max_duration_s_per_worker` caps of its own, enforced as `[task_caps]` is,
  and a run is bounded by `max_runs_per_day`. The run goes through the same
  account gates as any dispatch: it never starts on an account that is paused
  or outside its dispatch band, and it counts against that account's cap
  (ADR-0035: the per-account caps stay the only limit). `account` optionally
  pins it to one declared account; unset, the usual least-utilised choice
  applies.
- **Complete runs only submit.** Proposals are written per batch as each
  worker finishes. The auto-submit pass of section 7 happens once, when every
  batch has finished and validated. A run the supervisor's restart cut short
  is marked `incomplete` in its `run.json`, its worker is terminated if it is
  still alive, its proposals stay `pending`, and nothing is auto-submitted
  from it. Triage workers are not adopted across a restart as task workers are
  (ADR-0025).

### 4. Where triage state lives, and how a proposal is tied to its run

The triage state is **outside the queue directory**, which every task worker
can write:

```
<state_dir>/                   default ~/.claude_task_runner/triage/<queue-id>/
    run.lock
    runs/<run_id>/             input.json  prompt.md  snapshot/  output-<batch>.json  stream-<batch>.log  run.json
    proposals/<task_id>/proposal-<NNN>.json     one per request sequence
    vetoes/<run_id>.json
```

`<queue-id>` is the queue directory's name and the first 12 hex digits of the
SHA-256 of its resolved path. `<run_id>` is `YYYYMMDDTHHMMSSZ`. `state_dir`
is a setting, resolved by the one helper in `config/paths.py` that may call
`expanduser`. The responses stay in the queue, where a task needs them.
Proposals are not in `sidecar/<task_id>/`, so the asking worker never sees one,
and the request/response pairing (`queue.sidecar`) is untouched.

Where a file a worker could write would otherwise matter, it is bound to the
run instead. `run.json` holds the SHA-256 of **each proposal's fixed content**,
everything except its disposition fields, and the proposal records its
`run_id` and `queue_id`. `accept`, the release step of section 7 and
`triage status` recompute the digest and refuse a proposal that does not match,
or whose run is not in `run.json`. A proposal a worker wrote, or one edited
after the runner wrote it, therefore fails.

This is tamper-evidence against a stray write, through a worker's file tools or
by a confused process, not security against a hostile process running as the
same user: a worker that can run `Rscript` can write wherever that user can.
The stronger option is to run the supervisor as a user whose triage state no
task worker's user can write, which the existing per-account `linux_user` makes
possible, and the runner's checks are the same in both.

A `proposal-NNN.json` holds the rows of section 1 with the runner's `class`,
`auto_eligible` and `demotions`, and per question a `disposition`, which starts
`pending` and ends as one of:

- `agreed`: the operator took the proposed value (by `accept`, or by
  answering it themselves);
- `changed`: the operator answered differently, and `final_value` is recorded;
- `rejected`: the operator declined the proposal (`sidecar reject`) and will
  answer it themselves. The operator's own answer then turns it into `agreed`
  or `changed`;
- for an auto-submitted answer, `scheduled` (waiting out the veto window),
  `submitted` (written), then `kept`, `bulk_kept` or `vetoed` when its veto
  entry is reviewed (section 7), or `cancelled` (the class left `auto` before
  release);
- `stale`, or `moot` (answered by someone else).

`agreed` and `kept` are agreement; `changed` and `vetoed` are disagreement;
`rejected`, `bulk_kept`, `cancelled`, `stale` and `moot` are neither. Writes
are atomic, as for responses.

`sidecar list --json` gains a `triage` object per row (it never loses a key,
as ADR-0031 requires): the run id, `stale`, and per outstanding question its
class, proposed value, `auto_eligible` and disposition. The plain listing adds
a class tally after each row (`policy 2, ratify 1`), a marker for a sidecar
that `accept --class policy,verified` would answer whole, and a summary line.
`sidecar show` prints the proposal under each question. A listing with no
triage state is unchanged.

### 5. `sidecar accept` and `sidecar reject`

```
claude-task-runner sidecar accept [TASK [SEQ]] [--class C[,C...]] [--all]
    [--decisions FILE] [--apply] --queue Q
claude-task-runner sidecar reject REF [REF...] --reason TEXT --queue Q
```

`accept` is a dry run unless `--apply`, as `worktree reclaim` is. It selects
proposals by class or all of them, and answers a sidecar only when every
outstanding question is covered by the selection or by `--decisions`;
otherwise the sidecar is listed as left open with the questions that kept it
there. Unlike auto-submit, `accept` may take any class: that is the operator
ratifying names in bulk or taking the recommended option of a judgment, which
is what happened on 2026-12-10. **An answer written by `accept` is the
operator's decision**: it is `agreed` (or `changed`, through `--decisions`) at
once, has no veto window and no veto entry, and is the evidence that section 6
counts in the propose-only passes.

`--decisions FILE` is the file the operator wrote on 2026-12-10: a JSON
object mapping `"task_id/sequence/qid"` to `{"value": ..., "notes": ...}`. The
decision's value replaces the proposal's, its notes are appended, and the
disposition becomes `changed` when the value differs from the proposal's.
`accept` verifies the proposal's digest (section 4) and refuses a request
whose hash has changed, then writes through the shared function of section 10.
Each answer's `notes` ends with its provenance: `triage <run_id> class=<c>
by=<accept|auto>`.

`reject` records that the operator will answer a proposed question
themselves. It is not disagreement: the operator's own answer, found by the
next scan, sets the disposition to `agreed` or `changed` by comparing it with
the proposed value. An answer the operator writes with `sidecar answer`,
without `accept`, is scanned in the same way.

### 6. Modes, the per-class auto-submit switch, and the eligibility gate

```toml
[sidecar_triage]
enabled         = false
periodic        = false
state_dir       = ""                   # "" = ~/.claude_task_runner/triage/<queue-id>/
policy_files    = []                   # relative to the queue dir; required when enabled
brief_file      = ""                   # the queue's addendum to the prompt
min_outstanding = 10
max_age_s       = 21600
interval_s      = 3600
batch_sidecars  = 12
max_parallel    = 1
model           = "claude-opus-5-5"
effort          = "high"
account         = ""
max_tokens_per_worker     = 0          # 0 = unlimited, as [task_caps]
max_duration_s_per_worker = 5400
max_runs_per_day = 4
report_dir      = "reports"

[sidecar_triage.snapshot]
fetch       = true
queue_files = []                       # globs relative to the queue dir, copied into the snapshot

[[sidecar_triage.snapshot.repos]]
path  = "/path/to/registers/repository"
refs  = ["origin/main", "origin/claude/{task_id}"]
paths = ["inst/references/*.md"]

[sidecar_triage.verified]
validator           = []               # argv, run in the queue dir; empty = no `verified` class
validator_timeout_s = 120
branch_template     = "claude/{task_id}"

[sidecar_triage.classes.policy]
mode = "propose"                       # off | propose | auto
[sidecar_triage.classes.verified]
mode = "propose"                       # off | propose | auto
[sidecar_triage.classes.ratify]
mode = "propose"                       # off | propose
[sidecar_triage.classes.judgment]
mode = "propose"                       # off | propose

[sidecar_triage.auto]
required_reviewed_runs = 2
min_reviewed_per_run   = 10
max_disagreement_rate  = 0.0
veto_window_s          = 14400
```

`ratify` and `judgment` cannot be set to `auto`, and `verified` cannot be set
to `auto` with no validator: the load fails and names the table. A test
enumerates the class vocabulary and asserts each class is either in the
runner's single `AUTO_ELIGIBLE` set (`policy`, `verified`) or refused at load
and in the auto-submit path, so a class added later is refused until someone
decides it. `required_reviewed_runs` and `min_reviewed_per_run` must be at
least 1 and `max_disagreement_rate` in 0 to 1.

A class set to `auto` is submitted automatically only while it is **eligible**.
The evidence is the outcomes of proposals that were `auto_eligible` when made,
in complete runs, counted by class:

- A run **qualifies** when it has at least `min_reviewed_per_run` outcomes of
  the class that are agreement or disagreement (section 4), and none of its
  proposals of the class is still `pending`, `scheduled` or `submitted`.
  A run with fewer outcomes, or none, does not qualify and does not count.
  `bulk_kept` and `rejected` outcomes are not outcomes for this purpose.
- The class is eligible when there are at least `required_reviewed_runs`
  qualifying runs, and the **disagreement rate** is at most
  `max_disagreement_rate`. The rate is disagreement over agreement plus
  disagreement, across every complete run from the oldest of the most recent
  `required_reviewed_runs` qualifying runs up to now, so a bad small run after
  good ones still counts. With no runs, too few qualifying runs, or a
  denominator of 0 the class is not eligible.

This is the "propose-only for two passes" the operator asked for, as a gate
rather than a sentence. A class set to `auto` but not eligible falls back to
propose, and the run's summary and `sidecar triage status` say why ("policy: 1
of 2 qualifying runs"). Setting a class back to `propose` or `off` cancels its
scheduled releases (section 7).

### 7. Auto-submit, the veto window and the veto list

When a complete run ends, the auto-submit pass looks at each sidecar of the
run. It acts on a sidecar only if every outstanding question has a proposal
that is `auto_eligible` and in a class that is `auto` and eligible; the
proposals' digests, request hashes and the cited policy entries' text hashes
still match; the validator, run again, still passes every `verified` name; and
no question is outside the `auto` classes. It then **schedules** the answer:
each question gets a veto entry in state `scheduled` with `release_at` =
now + `veto_window_s` (default 4 h; 0 releases at once). Nothing is written to
the queue yet. The supervisor's triage tick **releases** the entries that are
due: it checks again that the class is still `auto`, the request is unchanged
and the questions are still outstanding (else the entries become `cancelled` or
`moot`), and writes the whole sidecar's response through the shared function of
section 10, with provenance in the notes. The entries become `submitted`, with
`submitted_at`.

**Why a delayed write.** A response makes its task eligible at the next tick, so
a veto that has to withdraw a response races the selector, and the CLI and the
supervisor share no lock. Two ways to close that race were weighed: a
`block_dispatch` row held for the window, and a per-task lock the dispatcher
also takes. The row has to be removed again, which is a rewrite of the queue's
register that the runner never does (ADR-0043 gives it one writer, the append),
and the queue's own pre-dispatch hook reads the row; the lock puts a new
acquisition on the dispatcher's path for every task to serve a rare command.
Writing the answer late needs neither: during the window no response exists,
the task is still `awaiting_sidecar`, and the only writer of the response is
the release step. A veto in the window is a cancellation. After release a veto
cannot withdraw (below).

The veto list is `vetoes/<run_id>.json`, one entry per auto-submitted
question, and is the record. Entries are written only for auto-submitted
answers; the answers the operator accepted are their own decisions
(section 5). An entry:

```json
{"n": 1, "ref": "task_id/3/q1", "class": "policy", "value": "A",
 "state": "scheduled", "release_at": "...", "submitted_at": null,
 "policy_ids": ["branch-landing"], "evidence": "...", "notes": "...",
 "recommended": "B", "differs_from_recommended": true,
 "dispatched_since": null, "review": null, "reason": ""}
```

The same list is rendered as Markdown to `<report_dir>/sidecar_triage_<run_id>.md`
(`reports/` by default, the queue's operator-facing directory), as a view and
not the record. Its entries are numbered `V1..Vn`, with the ones that differ
from the asker's recommendation first (they are where the triage said the
worker was wrong), and each carries the cited policy's text, its veto command
and its release time.

- `sidecar veto list [--run ID]` prints it.
- `sidecar veto add REF --reason TEXT` vetoes an entry. A `scheduled` entry is
  cancelled and nothing is written; the question stays open for the operator.
  A `submitted` entry is marked `vetoed` and the command reports whether the
  task has acted, with `dispatched_since` defined as: the task's state is no
  longer `awaiting_sidecar`, or its `last_started_at` is later than
  `submitted_at`. It changes no response. Correcting a released answer is an
  ordinary operator act on the task.
- `sidecar veto keep REF...` marks entries `kept`, one at a time: this is the
  agreement that section 6 counts.
- `sidecar veto review --run ID` closes a run's list for the merge gate and
  marks every unreviewed entry `bulk_kept`, which is not evidence. A blanket
  review therefore cannot make a class eligible.
- `sidecar veto status` exits non-zero while any entry is unreviewed or
  `scheduled`.

The consolidation skill (`runner-merge-claude-branches`) runs `sidecar veto
status` before it merges and stops while it is non-zero, so a reviewer sees the
answers before the branches they shaped land.

### 8. `sidecar ack`

```
claude-task-runner sidecar ack TASK SEQ --notes TEXT (--complete | --hold) --queue Q
```

Acknowledges a **zero-question** request without re-dispatching its task. It
refuses a request that asks questions (that is `answer`), a request that
already has a response, and a task a worker still holds. The task must be
`awaiting_sidecar`, or `completed` with `stop_reason:
operator_acked_notification` and no response yet, which is where a crash
between the two steps below leaves it, so that a re-run finishes the job. It
does the following, in this order, so that no moment leaves a resumable task
without its gate:

1. `--complete` (the task finished): set the state to `completed` with
   `stop_reason: operator_acked_notification` (a no-op if it already is).
   `--hold` (the task waits on something, a file for instance): make sure the
   block-list holds it. If `blocked_task_ids` does not list the task, append a
   row with `block_list.append_block_row` (the lock of ADR-0043) shaped like the
   terminal gate's row (ADR-0033) with `status: ACKED_NOTIFICATION`, and refuse
   if `[dispatch].dispatch_block_file` is unset, since nothing then can hold the
   task. After the append, re-read the list and fail loudly if the task is
   still not blocked.
2. Write the empty response, with the notes, through the shared function of
   section 10.

`--complete` does not move `todo/<task>.yaml` to `done/`: the runner owns no
queue layout, and a queue that wants the move keeps it in its own script.

### 9. Measuring accuracy

`claude-task-runner sidecar triage status` prints, per class and in total, the
proposals by disposition, the agreement rate over the reviewed ones, whether
each `auto` class is eligible and why not, and two figures about the triage's
value: how often it differed from the asker's recommendation, and how often the
operator then sided with the triage. `sidecar triage score` computes the same
table from files, with `--baseline PLAN.jsonl ... --decisions FILE` reading the
plan-row and decision files in the shape of 2026-12-10, mapping their
`name_auto` to `verified` and `name_ratify` to `ratify`, so a history that
predates the step is scored by the same code.

The scorer is a measuring instrument, so it has known-answer tests in the
runner's repository: hand-built proposals and responses whose per-class counts
and rates are fixed (all agreed scores 1.0 and none disagreed scores 0.0 per
class; one `changed` among four is 0.75 exactly; `stale`, `moot`, `rejected` and
`bulk_kept` change neither numerator nor denominator; an empty or all-excluded
class reports "no reviewed proposals", never 0/0 as a rate; a bad run after two
good ones moves the rate). The files of 2026-12-10 are the first fixture but
stay in the queue's repository, which holds the operator's data; the runner's
tests use synthetic files of the same shape. Scored by `--baseline`, they give:
96 questions (18 `policy`, 17 `verified`, 41 `ratify`, 20 `judgment`, by the
worker's claimed class, since no validator ran then); `ratify` agreement 41 of
41; `judgment` agreement 20 of 20; the 35 answers given by rule recorded as
`kept`, since the review vetoed none; the triage differing from the asker's
recommendation on 27, with the operator siding with the triage on all 27. The
`kept` rows are an assumption (no veto was recorded because none existed to
record), and `sidecar triage score` says so in its output.

### 10. What is new, and what changes in existing code

Nothing here reuses an API unchanged. The implementation adds or changes:

- **`choose_account` and `evaluate_caps` read only what they need.**
  `choose_account` reads `task.account` and nothing else of the task;
  `evaluate_caps` reads the two cap overrides. Both are narrowed to take those
  values, and the task paths pass them as now. A **synthetic `Task` is
  rejected**: it would go through `dispatch_task`, which writes a state file per
  task id, so the run would appear in `queue states`, meet the reaper and
  adoption, and need a `todo/` entry to be explainable.
- **The slot type gains a kind.** `DispatchSlot` and `InFlightRecord` take
  `kind` (`task` by default, so a persisted `supervisor.json` still reads, or
  `triage`). A triage slot counts against its account's cap (ADR-0035), and
  whatever matches in-flight records to task state must skip it.
- **The answer-writing code moves out of the CLI.** `_check_answers_cover_request`
  and `_merge_existing_answers` are private to `cli/sidecar_cmd.py`. They move
  into `queue/sidecar.py` as one public function that `answer`, `accept`, `ack`
  and the release step share.
- **The request-hash refusal is new.** `sidecar answer` has none today. The
  shared function takes an optional expected request hash and refuses a request
  that no longer matches it; `accept` and the release step pass it, `answer` does
  not.
- **Triage state, validation and the guard are new modules:** the state
  directory helper in `config/paths.py`, the policy-index parser, the snapshot
  builder, the proposal and run schemas, the validator runner and the manifest
  guard.
- **The live test is new.** The `live` marker exists (`CTR_RUN_LIVE_TESTS=1`,
  skipped by CI) but no test uses it. The first is the one that runs the real
  `claude` with the flags of section 3 and asserts that a Bash call and a Write
  are refused, and that a file outside the snapshot cannot be read.
- **`TaskState`, `TaskHold` and the selector are unchanged.**

### 11. Implementation order

One accepted design, built in two phases. This is ordering, not a cut.

- **Phase 1: everything the two propose-only passes need.** The state
  directory and the run-to-proposal binding; the policy index and the
  validator contract; the snapshot, the restricted worker and the guard;
  `sidecar triage run` and the supervisor pass; proposals and the
  `sidecar list` and `show` additions; `sidecar accept` with `--decisions`,
  `sidecar reject`; `sidecar ack`; `sidecar triage status` and `score`; the
  shared answer-writing function; the narrowed account and caps functions and
  the slot kind. In this phase no class can be set to `auto`.
- **Phase 2: auto-submit.** The `auto` mode and the eligibility gate, the veto
  window and release step, the veto list and its commands, and the gate in the
  consolidation skill. It is built while the two propose-only passes produce
  the evidence its gate requires.

### 12. What the queue owns

The policy files, the validator, the brief addendum and the registers the
worker reads belong to the queue, and their paths come from `[sidecar_triage]`.
The runner makes no assumption about what they say beyond the formats of
sections 1.1 and 1.2. The queue converts `policies/sidecar-answering-policies.md`
to the marker format (an `id` and an `auto` flag for every rule it wants cited)
and writes the validator. When the step lands, `_scripts/submit_sidecar_plan.py`
and `_scripts/ack_notification_sidecar.py` are obsolete (`sidecar accept` and
`sidecar ack`), and `_scripts/sidecar_triage/BRIEF.md` shrinks to its
queue-specific addendum.

### The operator's choices

The operator accepted these on 2026-12-10, with the ADR still `proposed`.

| choice | decided |
|---|---|
| Trigger | the `run` command, and an opt-in supervisor pass on a threshold or an age, switched on after the two propose-only passes |
| Account | none of its own: the usual account choice and gates, a per-worker cap and a per-day cap |
| Model, effort | `claude-opus-5-5`, `high` |
| Auto-submit classes | `policy` and `verified` only; two qualifying runs of 10 or more reviewed questions, zero disagreement |
| Read-only strength | a worker with no shell, tools `Read`, `Grep`, `Glob` in a snapshot, and a guard on the snapshot, the policy files and the triage state (the review of this ADR replaced the earlier allow-listed git commands, which can write and execute) |
| Merge gate | the consolidation skill stops on an unreviewed veto list |
| Partial answers | whole sidecars only |
| Class names | `policy`, `verified`, `ratify`, `judgment` |

## Alternatives considered

- **Let the asking worker apply the policies itself.** Its recommendation was
  wrong on a fact a grep could check for 27 of the 96 questions on
  2026-12-10, and a worker that answers for itself has no check. The
  independent one is the point.
- **Make the triage a queue task.** It would inherit the readiness gates and
  state accounting, but it would need a `todo/` file per run, a worktree from
  the pre-dispatch hook and a state file, and it would count among the queue's
  tasks and its loop guards. A run is not a task of the queue.
- **Give the triage worker read-only Bash.** An allow-list of `git show`,
  `git grep`, `git log`, `git ls-remote` and `git cat-file` is not read-only:
  those commands take options that write files or run commands, and the
  settings of the user and the project merge into the worker's permissions. A
  snapshot the runner builds, with no shell, has no such options to forbid.
- **Let the worker write the proposals.** The manual pass did, each agent in a
  directory of its own because agents that share one overwrite each other's
  files. A worker with no write tool needs no such rule, and the runner's
  validation sits between its words and the disk.
- **Keep the triage state in the queue's `.claude_task_runner/`.** Every task
  worker can write the queue directory, so a resumed asking worker could write
  a proposal the runner would accept. The state lives outside it, and each
  proposal is tied to its run by a digest.
- **Take the class from the worker.** A worker that labels a new name
  `verified`, or cites a rule that does not apply, would put it in an `auto`
  class. The runner decides the class: a policy id from a structured index with
  an `auto` flag, and a deterministic validator. A rule that is cited but does
  not apply is still possible, and is what the veto list and the evidence gate
  are for.
- **Answer the policy questions of a mixed sidecar and leave the rest open.**
  It shortens the operator's list and changes nothing for the task, which
  waits for the last question. It also lets a later operator decision change
  the context an earlier answer assumed. The per-sidecar rule is simpler to
  audit and to cancel. Revisit it after the first scorecard.
- **Auto-submit as soon as the classes are configured.** The 2026-12-10 pass
  is evidence that the classifications can be right, which is why `auto`
  exists at all, but a classification that is wrong lands in the register or
  the model library and becomes precedent. The evidence gate turns the
  operator's "two passes" into a check that cannot be skipped by editing one
  line of TOML.
- **Write the answer at once and withdraw it on a veto.** It races the
  selector (section 7). A block-list row for the window, or a per-task lock in
  the dispatcher, would close the race at the cost of a register rewrite the
  runner does not do, or a new acquisition on every dispatch.
- **Two independent triage workers that must agree before an auto-submit.**
  It would cut the misclassification risk and double the cost. Not for the
  first version: the policy index, the validator, the evidence gate and the veto
  list bound the risk, and the scorecard shows whether more is needed.
- **A synthetic `Task` for the triage run.** It reuses the account and caps
  code unchanged and drags the run into task state (section 10).

## Consequences

- The operator reads one veto list and one list of what is left, and answers
  only judgments and new families: on 2026-12-10's mix, 61 of the 96
  questions.
- Every answer given from a proposal is attributable (`notes` carry the run
  and class), and every answer given by rule is on a veto list and waits out a
  window. Every disagreement is a recorded number, so the move to `auto` rests
  on measured agreement.
- A run costs Opus tokens per batch. `max_runs_per_day`,
  `max_tokens_per_worker` and the account gates bound it, and the account's own
  caps limit what it displaces.
- The triage worker sees what the runner puts in its snapshot and nothing else.
  A register on a ref that is not configured is invisible to it, and the
  validator is where a name is checked against every ref the queue cares about.
  The queue pays for this in configuration (`snapshot.repos`) and in a
  validator it must write.
- An auto-submitted answer reaches its task after the veto window (4 h by
  default). That is the price of a veto that can still cancel.
- The triage adds a state tree outside the queue, a TOML table and about a
  dozen subcommands. `sidecar list`, `show` and `answer` keep their current
  behaviour for a queue that never enables it.
- `sidecar ack` replaces a hand-made two-step (gate row, then response) whose
  wrong order re-dispatched finished tasks, with one command that does the
  steps in the safe order and can be re-run after a crash.
- The tamper-evidence of section 4 does not hold against a hostile process of
  the same user. Running the supervisor as a separate user closes that, and is
  an option for the operator, not a requirement.
- The scorer's `kept` outcome for the 2026-12-10 answers nobody vetoed
  overstates agreement if the operator did not look at them. Going forward a
  blanket review does not count as agreement, and a run with unreviewed entries
  neither qualifies for the gate nor passes the merge gate.

## Reversibility

High. The step is off by default and writes only under its own state
directory, plus the responses it submits, which carry their provenance in
`notes`. Removing `[sidecar_triage]` stops it. The subcommands `accept`,
`reject`, `veto` and `triage` do nothing without it; `ack` stands alone. The
narrowed account and caps functions and the slot `kind` are compatible with the
code they replace, so reverting the triage leaves them in place.
