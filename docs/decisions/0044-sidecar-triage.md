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
| `name_auto` | a name that is a well-formed member of an existing family, no existing canonical covers it, register grep as evidence | 17 |
| `name_ratify` | a name that opens a new family or concept | 41 |
| `judgment` | a modelling decision no policy covers | 20 |

The agents differed from the asking worker's own recommendation on **27 of the
96** questions (14 `name_ratify`, 7 `judgment`, 4 `policy`, 2 `name_auto`),
mostly on facts a grep could check: a name already registered, a precedent
misdescribed, a duplicate task. That is why the worker must not answer for
itself. The operator then ratified all 41 names and took the triage's
recommended option on all 20 judgments, and recorded no objection to the 35
answers given by rule. But only 14 of the 53 question sidecars had every question
in `policy` or `name_auto`, so most sidecars still needed the operator for at
least one question.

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

## Decision

The runner gets a **sidecar triage step**: an independent agent answers the
open questions that the queue's written policies settle, in two modes
(propose-only, then auto-submit per class), and every answer it gives lands on
a veto list that the operator reviews. A new `[sidecar_triage]` table in the
queue TOML configures it, off by default, and a new family of
`claude-task-runner sidecar` subcommands drives it. Six rules hold throughout:

1. **The worker that asked never answers.** The triage worker is a fresh
   agent that sees the request text and the policies, not the asking worker's
   session. The asker's `recommended` option is passed to it as an unverified
   claim to check.
2. **Only a written policy may settle a question.** The runner never answers
   a `judgment` or a `name_ratify` question. This is fixed in code, not
   configured (section 6).
3. **Whole sidecars only.** A response is written only when every outstanding
   question of the request is answered. The triage never writes a partial
   response (ADR-0031 allows one only with an explicit `--allow-partial`),
   because a task stays `awaiting_sidecar` until the last question is answered
   and a partial answer would only hide what is still open.
4. **Proposals first.** Auto-submit is per class, off until the class has
   earned it from recorded outcomes (section 6).
5. **Nothing the runner answers by rule is unreviewed.** Every such answer is
   on a veto list (section 7), with the policy it relied on.
6. **Fail loud.** An unreadable policy file, an output that is not the
   expected JSON, an answer that is not one of the offered options and a
   run that changed what it must not change are errors with a typed reason,
   never an empty result. "Nothing to triage" is its own, exit-0 outcome.

### 1. Classes and proposals

The class vocabulary is closed at four (`policy`, `name_auto`, `name_ratify`,
`judgment`), the names the policy files and the 2026-12-10 fixture already
use. A queue with no naming concept leaves the two `name_*` classes empty.

The worker returns one JSON object as its final message, one entry per
outstanding question (the shape of the 2026-12-10 plan rows):

```json
{"task_id": "...", "sequence": 3, "qid": "q1",
 "class": "policy",
 "value": "A",
 "notes": "what the resuming worker must know; <= 600 chars",
 "policy": "a quote from, or heading of, the policy relied on",
 "evidence": "the greps run and what they found; <= 400 chars",
 "recommended": "the asker's recommended value",
 "agrees_with_recommended": true,
 "judgment_question": null}
```

For a `judgment` question `judgment_question` carries a self-contained
question for the operator, with 2 to 4 options and the recommended one first.
The runner validates before it writes anything:

- `class` is one of the four; `value` is one of the question's option values
  (a list of them for `multi_select`), or free text only where the question's
  `allow_free_text` is true;
- a `policy` or `name_auto` proposal quotes its policy, and **the quote must
  occur in one of the configured policy files** (whitespace-normalised,
  case-insensitive). A citation that is not found demotes the question to
  `judgment`, with no prepared question (the operator answers it from the
  request itself): a rule nobody can point at is not a rule;
- the rows cover exactly the questions of the batch the worker was given. A
  missing row leaves that question for the next run; an unknown or repeated
  one fails the batch.

A proposal records the SHA-256 of the request file it answered and of the
policy files it read. A question whose request has changed since, or that
has been answered since, is `stale` and is not answered from the proposal.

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
  `triage/run.lock`, an exclusive `flock` taken with no wait), nor past
  `max_runs_per_day` (default 4).

Questions that have a current proposal are not triaged again. A run that
finds nothing to triage exits 0 and says so.

### 3. How the triage worker is dispatched

A triage run is **not a queue task**. It has no `todo/` YAML, no state file
and no pre-dispatch hook, so it cannot alter `queue states` counts, readiness
gates or the task's re-dispatch loop guard (ADR-0027). It reuses the
dispatcher's account choice, `CLAUDE_CONFIG_DIR` and `sudo` wrapping, stream
parser and cap enforcement, with its own argv.

- **Fresh.** No `--resume`, `--no-session-persistence`, a new working
  directory per run (`triage/runs/<run_id>/`). The run renders
  `input.json` there (each outstanding question with its request's summary,
  context and options, plus the asker's recommendation) and a prompt. The
  prompt is the runner's generic instructions, the class definitions and the
  output schema, then the queue's addendum (`brief_file`, which holds what
  only the queue knows: which registers to grep and how) and the policy
  files.
- **Batched.** At most `batch_sidecars` sidecars (default 12) per worker, at
  most `max_parallel` workers at once (default 1), so one worker's output
  stays small and one failed batch costs one batch.
- **Read-only.** The worker is given a closed tool set: `--tools
  Read,Grep,Glob,Bash`, with Bash limited by `--allowedTools` to read-only
  patterns (`git show`, `git grep`, `git ls-tree`, `git ls-remote`, `git log`,
  `git cat-file`, `git rev-parse`, plus `[sidecar_triage].bash_allow`). There
  is no Write or Edit tool and no `acceptEdits` mode. `--add-dir` grants the
  run directory and the `read_dirs` (the queue's registers repository, the
  task worktrees' parent directory). The worker writes nothing: the runner
  parses its final message and writes the proposals itself. A live test
  (`tests/live`) proves under the installed CLI that a Write and an unlisted
  Bash command are refused.

  The runner does not trust the restriction alone. Before and after each
  worker it compares a manifest of what the worker could have touched and
  nobody else is writing while a task is parked: the request and response
  files of its batch, the block-list file's size and mtime, and `git status
  --porcelain` plus `HEAD` of the `working_dir` of every task in the batch
  (all `awaiting_sidecar`, so no worker holds them). Any difference **taints**
  the run: its output is discarded, nothing is proposed, a
  `sidecar_triage_tainted` event names the paths, and the command exits
  non-zero. A false alarm (an operator edit in that window) costs a rerun and
  errs in the safe direction. Where the operator wants an OS-level guarantee,
  pinning the run to an account whose `linux_user` has read-only access to the
  queue provides it, and the guard still runs.
- **Its own budget.** `model` and `effort` are settings (defaults
  `claude-opus-5-5` and `high`; the effort is checked against
  `[effort_levels]`, ADR-0010). Each worker has `max_tokens_per_worker` and
  `max_duration_s_per_worker` caps of its own, enforced as `[task_caps]` is,
  and a run is bounded by `max_runs_per_day`. The run goes through the same
  account gates as any dispatch: it never starts on an account that is paused or outside its
  dispatch band, and it takes one of that account's slots (ADR-0035: the
  per-account caps stay the only limit). `account` optionally pins it to one
  declared account; unset, the usual least-utilised choice applies.
- **Complete runs only submit.** Proposals are written per batch as each
  worker finishes. The auto-submit pass and the veto list happen once, when
  every batch has finished and validated. A run the supervisor's restart cut
  short is marked `incomplete` in its `run.json`, its proposals stay
  `pending` and nothing is auto-submitted from it.

### 4. Where proposals live, and how `sidecar list` shows them

```
<queue>/.claude_task_runner/triage/
    run.lock
    runs/<run_id>/        input.json  prompt.md  output-<batch>.json  stream-<batch>.log  run.json
    proposals/<task_id>/proposal-<NNN>.json     one per request sequence
    vetoes/<run_id>.json
    withdrawn/<task_id>/<NNN>-<qid>.<timestamp>.json     an answer removed by a veto
```

`<run_id>` is `YYYYMMDDTHHMMSSZ`. Proposals sit outside `sidecar/<task_id>/`
so the asking worker, which reads that directory, never sees one, and the
request/response pairing (`queue.sidecar`) is untouched. A
`proposal-NNN.json` holds the proposal rows of section 1 and, per question, a
`disposition`, which starts `pending` and ends as one of:

- `agreed`: the operator took the proposed value (by `accept`, or by
  answering it themselves);
- `changed`: the operator answered differently, and `final_value` is recorded;
- `rejected`: the operator declined the proposal (`sidecar reject`);
- `submitted`, for a `policy` or `name_auto` answer the runner wrote (`by:
  auto`, or `by: accept` for a bulk accept), until its veto entry is reviewed,
  then `kept` or `vetoed`;
- `stale`, or `moot` (answered by someone else).

`agreed` and `kept` are agreement; `changed`, `rejected` and `vetoed` are
disagreement; `stale` and `moot` count as neither. Writes are atomic, as for
responses.

`sidecar list --json` gains a `triage` object per row (it never loses a key,
as ADR-0031 requires): the run id, `stale`, and per outstanding question its
class, proposed value and disposition, and `auto_submittable` for a sidecar
whose every outstanding question has a valid proposal in a class whose mode
is `auto`. The plain listing adds a class tally after each row (`policy 2,
name_ratify 1`), a marker for a sidecar that `accept --class
policy,name_auto` would answer whole, and a summary line. `sidecar show`
prints the proposal under each question. A listing with no `[sidecar_triage]`
data is unchanged.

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
is what happened on 2026-12-10.

`--decisions FILE` is the file the operator wrote on 2026-12-10: a JSON
object mapping `"task_id/sequence/qid"` to `{"value": ..., "notes": ...}`. The
decision's value replaces the proposal's, its notes are appended, and the
disposition becomes `changed` when the value differs from the proposal's.
The responses are written by the same code as `sidecar answer` (the
coverage check and `--merge` of ADR-0031), refusing a request whose hash has
changed. Each answer's `notes` ends with its provenance:
`triage <run_id> class=<c> by=<auto|accept>`. `reject` records that the
operator will answer a proposed question themselves, so a proposal that the
operator never takes does not stay `pending` forever.

An answer the operator writes with `sidecar answer`, without `accept`, still
counts: the next scan sets the proposal's disposition to `agreed` or
`changed` by comparing the response with the proposed value.

### 6. Modes, and the per-class auto-submit switch

```toml
[sidecar_triage]
enabled         = false
periodic        = false
policy_files    = []                   # relative to the queue dir; required when enabled
brief_file      = ""                   # the queue's addendum to the prompt
read_dirs       = []
bash_allow      = []
min_outstanding = 10
max_age_s       = 21600
interval_s      = 3600
batch_sidecars  = 12
max_parallel    = 1
model           = "claude-opus-5-5"
effort          = "high"
account         = ""
max_tokens_per_worker    = 0           # 0 = unlimited, as [task_caps]
max_duration_s_per_worker = 5400
max_runs_per_day = 4
report_dir      = "reports"

[sidecar_triage.classes.policy]
mode = "propose"                       # off | propose | auto
[sidecar_triage.classes.name_auto]
mode = "propose"
[sidecar_triage.classes.name_ratify]
mode = "propose"                       # off | propose
[sidecar_triage.classes.judgment]
mode = "propose"                       # off | propose

[sidecar_triage.auto]
required_reviewed_runs = 2
min_reviewed_questions = 10
max_veto_rate          = 0.0
```

`name_ratify` and `judgment` cannot be set to `auto`: the load fails and names
the class. A test enumerates the class vocabulary and asserts each class is
either in the runner's single `AUTO_ELIGIBLE` set (`policy`, `name_auto`) or
refused at load and in the auto-submit path, so a class added later is
refused until someone decides it.

A class set to `auto` is submitted automatically only while it has earned it.
It is **eligible** when the last `required_reviewed_runs` complete runs that
proposed at least one question of the class (a) have none of that class still
`pending` or `submitted`, (b) hold at least `min_reviewed_questions` of it
between them, and (c) show a disagreement rate (`changed`, `rejected` and
`vetoed` over all the agreement and disagreement outcomes) of at most
`max_veto_rate`. This
is the "propose-only for two passes" the operator asked for, as a gate rather
than a sentence. A class set to `auto` but not eligible falls back to
propose, and the run's summary and `sidecar triage status` say why ("policy:
1 of 2 reviewed runs"). Auto-submit also refuses a proposal whose policy
files have changed since the run (their hash), whose citation no longer
occurs in them, whose request has changed, or whose sidecar has any
outstanding question outside the `auto` classes.

### 7. The veto list

Each run writes `vetoes/<run_id>.json`, the record of every question the
runner answered by rule from its proposals: the auto-submitted answers when the
run ends, and later the `policy` and `name_auto` answers `accept` writes from
them. A `name_ratify` or `judgment` answer is not on it: only the operator
gives one, and `accept` is that decision. An entry:

```json
{"n": 1, "ref": "task_id/3/q1", "class": "policy", "value": "A",
 "submitted_by": "auto", "submitted_at": "...", "response_path": "...",
 "policy": "...", "evidence": "...", "notes": "...",
 "recommended": "B", "differs_from_recommended": true,
 "dispatched_since": false, "review": null, "reason": ""}
```

The same list is rendered as Markdown to `<report_dir>/sidecar_triage_<run_id>.md`
(`reports/` by default, the queue's operator-facing directory), entries numbered
`V1..Vn`, the ones that differ from the asker's recommendation first (they are
where the triage said the worker was wrong), each with its veto command.
`sidecar veto list [--run ID]` prints it; `sidecar veto add REF
--reason TEXT` marks an entry `vetoed`; `sidecar veto review --run ID` marks
every remaining entry `kept`; `sidecar veto status` exits non-zero while any
entry is unreviewed.

A veto cannot undo work a task has already done with the answer. So:

- if the task has not started a run since the answer (`dispatched_since` is
  false), the answer is **withdrawn**: removed from the response (the other
  answers stay, so the question is open again by ADR-0031's rule) and the
  removed answer is kept under `withdrawn/`;
- otherwise the entry is marked `vetoed` with `dispatched_since: true`, nothing
  is changed, and the command says the task has acted on the answer, so the
  operator can queue the rework.

Either way the outcome feeds section 9. The consolidation skill
(`runner-merge-claude-branches`) runs `sidecar veto status` before it merges
and stops while any entry is unreviewed, so a reviewer sees the answers
before the branches they shaped land.

### 8. `sidecar ack`

```
claude-task-runner sidecar ack TASK SEQ --notes TEXT (--complete | --hold) --queue Q
```

Acknowledges a **zero-question** request without re-dispatching its task. It
refuses a request that asks questions (that is `answer`), a request that
already has a response, a task that is not `awaiting_sidecar` and a task a
worker still holds. It does the following, in this order, so that no moment
leaves a resumable task without its gate, and a re-run after a crash finishes
the job:

1. `--complete` (the task finished): set the state to `completed` with
   `stop_reason: operator_acked_notification`. `--hold` (the task waits on
   something, a file for instance): make sure the block-list holds it. If
   `blocked_task_ids` does not list the task, append a row with
   `block_list.append_block_row` (the lock of ADR-0043) shaped like the
   terminal gate's row (ADR-0033) with `status: ACKED_NOTIFICATION`, and refuse
   if `[dispatch].dispatch_block_file` is unset, since nothing then can hold the
   task. After the append, re-read the list and fail loudly if the task is
   still not blocked.
2. Write the empty response, with the notes, through the writer `sidecar
   answer` uses.

`--complete` does not move `todo/<task>.yaml` to `done/`: the runner owns no
queue layout, and a queue that wants the move keeps it in its own script.

### 9. Measuring accuracy

`claude-task-runner sidecar triage status` prints, per class and in total, the
proposals by disposition, the agreement rate over the reviewed ones, whether
the class is eligible for `auto` and why not, and two figures about the
triage's value: how often it differed from the asker's recommendation, and how
often the operator then sided with the triage. `sidecar triage score` computes
the same table from files, with `--baseline PLAN.jsonl ... --decisions FILE`
reading the plan-row and decision files in the shape of 2026-12-10, so a
history that predates the step is scored by the same code.

The scorer is a measuring instrument, so it has known-answer tests in the
runner's repository: hand-built proposals and responses whose per-class counts
and rates are fixed (all agreed scores 1.0 and none disagreed scores 0.0 per
class; one `changed` among four is 0.75 exactly; `stale` and `moot` change
neither numerator nor denominator; an empty or all-excluded class reports "no
reviewed proposals", never 0/0 as a rate). The files of 2026-12-10 are the
first fixture but stay in the queue's repository, which holds the operator's
data; the runner's tests use synthetic files of the same shape. Scored by
`--baseline`, they give: 96 questions (18 `policy`, 17 `name_auto`, 41
`name_ratify`, 20 `judgment`); `name_ratify` agreement 41 of 41; `judgment`
agreement 20 of 20; the 35 answers given by rule recorded as `kept`, since the
review vetoed none; the triage differing from the asker's recommendation on 27,
with the operator siding with the triage on all 27. The `kept` rows are an
assumption (no veto was recorded because none existed to record), and
`sidecar triage score` says so in its output.

### 10. What the queue owns

The policy files, the brief addendum and the registers the worker greps belong
to the queue, and their paths come from `[sidecar_triage]`. The runner makes
no assumption about what they say. When the step lands,
`_scripts/submit_sidecar_plan.py` and `_scripts/ack_notification_sidecar.py`
are obsolete (`sidecar accept` and `sidecar ack`), and
`_scripts/sidecar_triage/BRIEF.md` shrinks to its queue-specific addendum.

### Choices that are the operator's

The ADR proposes these defaults, each with an alternative.

| choice | proposed | alternative |
|---|---|---|
| Trigger | the `run` command, and an opt-in supervisor pass on a threshold or an age, switched on only after the two propose-only passes | a fixed schedule; the command only |
| Account | none of its own: the usual account choice and gates, a per-run cap and a per-day cap | `account = "<name>"` to pin a dedicated account |
| Model, effort | `claude-opus-5-5`, `high`, because the overrides were facts a careful grep finds | `medium`, cheaper, less thorough |
| Auto-submit classes | `policy` and `name_auto` only; two reviewed runs, 10 questions, no disagreement | three runs; a nonzero veto rate |
| Read-only strength | the closed tool set plus the post-run guard | the same, plus an OS-level read-only `linux_user` |
| Merge gate | the consolidation skill stops on an unreviewed veto list | warn only |

## Alternatives considered

- **Let the asking worker apply the policies itself.** Its recommendation was
  wrong on a fact a grep could check for 27 of the 96 questions on
  2026-12-10, and a worker that answers for itself has no check. The
  independent one is the point.
- **Make the triage a queue task.** It would inherit the readiness gates and
  state accounting, but it would need a `todo/` file per run, a worktree from
  the pre-dispatch hook and a state file, and it would count among the queue's
  tasks and its loop guards. A run is not a task of the queue.
- **Let the worker write the proposals.** The manual pass did, each agent in a
  directory of its own because agents that share one overwrite each other's
  files. A worker with no write tool needs no such rule, and the runner's
  validation sits between its words and the disk.
- **Answer the policy questions of a mixed sidecar and leave the rest open.**
  It shortens the operator's list and changes nothing for the task, which
  waits for the last question. It also lets a later operator decision change
  the context an earlier answer assumed. The per-sidecar rule is simpler to
  audit and to withdraw.
- **Auto-submit as soon as the classes are configured.** The 2026-12-10 pass
  is evidence that the classifications can be right, which is why `auto`
  exists at all, but a classification that is wrong lands in the register or
  the model library and becomes precedent. The evidence gate turns the
  operator's "two passes" into a check that cannot be skipped by editing one
  line of TOML.
- **Two independent triage workers that must agree before an auto-submit.**
  It would cut the misclassification risk and double the cost. Not for the
  first version: the citation check, the evidence gate and the veto list bound
  the risk, and the scorecard shows whether more is needed.
- **A veto that always undoes the answer.** It cannot: a task that has run
  has acted. The veto records the disagreement either way and withdraws the
  answer only where that is still possible.

## Consequences

- The operator reads one veto list and one list of what is left, and answers
  only judgments and new families: on 2026-12-10's mix, 61 of the 96
  questions.
- Every answer given from a proposal is attributable (`notes` carry the run
  and class), and every rule-given answer is on a veto list. Every
  disagreement is a recorded number, so the move to `auto` rests on measured
  agreement.
- A run costs Opus tokens per batch. `max_runs_per_day`,
  `max_tokens_per_worker` and the account gates bound it, and the account's own
  caps limit what it displaces.
- The triage adds a state tree under `.claude_task_runner/triage/`, a TOML
  table and about ten subcommands. `sidecar list`, `show` and `answer` keep
  their current behaviour for a queue that never enables it.
- `sidecar ack` replaces a hand-made two-step (gate row, then response) whose
  wrong order re-dispatched finished tasks, with one command that does the
  steps in the safe order.
- The read-only guard can give a false alarm when someone else touches a parked
  task's worktree during a run. That costs a rerun, not a wrong answer.
- The scorer's `kept` outcome for answers nobody vetoed overstates agreement if
  the operator did not look at them. The veto list is the remedy: a run with
  unreviewed entries blocks the consolidation merge and does not count toward
  eligibility.

## Reversibility

High. The step is off by default and writes only under `triage/`, plus the
responses it submits, which carry their provenance in `notes` and can be
found and withdrawn with `sidecar veto`. Removing `[sidecar_triage]` stops
it; the subcommands `ack`, `accept` and `veto` do nothing without it, except
`ack`, which stands alone.
