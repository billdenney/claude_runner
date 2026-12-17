# ADR-0047: A task is a workload and its parameters; a workload is a template, a context bundle and an output contract

- **Date:** 2026-12-17
- **Status:** proposed (revisit by 2027-03-31)
- **Related:** ADR-0013 (pre- and post-dispatch hooks), ADR-0020 (complete only
  with an output artifact), ADR-0023 (`working_dir_template`), ADR-0030 (readiness
  gates), ADR-0032 (unpushed-commit evidence), ADR-0036 (`depends_on` holds),
  ADR-0045 (backends and capabilities), ADR-0046 (tiers), ADR-0048 (agents)

## Context

The runner's one queue extracts population PK models from papers into
nlmixr2lib. Nothing in the runner is specific to that, but the task format makes
each task a self-contained copy of its instructions:

- **The prompt is a filled-in template.** In a sample of 400 queued tasks
  (2026-12-17) the median prompt is 2,252 characters; 296 open with the same 120
  characters, and two prompts picked at random share 856 of about 2,200. Each is
  one of about 23 templates with the paper's author, year, PMID, modality, drug,
  target directory, file name and paths written in. Changing the instructions
  means rewriting thousands of files, and nothing records which template a task
  came from.
- **Context is absolute paths on one host.** The prompt points at
  `/home/bill/gitlab/nlmixr2lib_ingestion/papers/PMID_…/…_pmc.xml`, and every task's
  `working_dir` is a linked worktree of `/home/bill/github/nlmixr2/nlmixr2lib`.
  A worker running as another user (ADR-0045 §8) cannot read those paths, a worker
  on another host (ADR-0048) does not have them, and the worktree is refused for
  `agy` because it is a way into the operator's repository.
- **What counts as done is spread out.** ADR-0020 (an output artifact), ADR-0032
  (no unpushed commits), `deliverable_paths` and the queue's post-dispatch hook
  each check part of it.
- **There are no data rules.** A licensed PDF goes wherever its task is
  dispatched. With one provider that was fixed; with tiers (ADR-0046) it is decided
  per dispatch.

The operator's request (2026-12-17): work that shares a prompt and context (a PDF,
its Docling extraction, code from a repository, the skills, and other inputs)
should be one definition, and the runner should run any such workload.

## Decision

### 1. A workload is a named, versioned definition in the queue

A workload is a directory `workloads/<name>/` in the queue, holding
`workload.toml` and the files it names. It has five parts.

```toml
# workloads/extract-model/workload.toml
version = 3
prompt = "prompt.md"          # a template: {paper.first_author}, {context.pmc_xml.path}, ...
tier = "strong"               # ADR-0046
effort = "high"
skills = ["extract-literature-model", "agent-stop-and-ask", "agent-bash-patterns"]
needs_capabilities = ["git_guard", "skills"]
scorer = "scorers/extract-model.py"   # optional: grades a result for calibration (ADR-0046 §5)

[parameters]                  # what each task supplies
paper = { type = "table", fields = ["pmid", "first_author", "year", "modality", "drug"] }
target_subdir = { type = "string", choices = ["specificDrugs", "..."] }

[[context]]
name = "repo"
kind = "git"
url = "git@github.com:nlmixr2/nlmixr2lib.git"
ref = "origin/main"
mode = "worktree-or-clone"    # §3
data_rules = ["public-code"]

[[context]]
name = "pmc_xml"
kind = "artifact"
from = "papers/PMID_{paper.pmid}/PMID_{paper.pmid}_pmc.xml"
data_rules = ["pmc-open-access"]

[[context]]
name = "docling"
kind = "artifact"
from = "papers/PMID_{paper.pmid}/docling.md"
optional = true
data_rules = ["pmc-open-access"]

[output]
branch = "claude/{task.id}"   # pushed, holding a commit made by this attempt (ADR-0048 §6)
files = ["inst/modeldb/{target_subdir}/*.R"]
reports = true                # reports/<task id>/ may be written
sidecar = true                # the stop-and-ask protocol is available
check = "checks/extract-model.sh"   # optional; §6
```

1. **Prompt template.** The prompt is the template with the task's parameters and
   the resolved context locations filled in.
2. **Context bundle.** The named inputs (§3).
3. **Requirements.** Tier and effort (ADR-0046), skills and capabilities
   (ADR-0045 §8).
4. **Data rules** on every input (§4).
5. **Output contract.** What the run must leave to be called complete (§6).

### 2. A task names a workload and its parameters

```yaml
id: 034-vande_2018_certolizumab
workload: extract-model
parameters:
  paper: { pmid: 29178286, first_author: Vande Casteele, year: 2018,
           modality: IgG, drug: certolizumab }
  target_subdir: specificDrugs
```

`Task.prompt` and `Task.working_dir` stay, for tasks that are not workloads
(today's form, which every existing task keeps). A task has a `workload` or a
`prompt`, not both. It may override the workload's tier, effort and caps
(ADR-0046 §2 gives the order); it may not add inputs, so the workload's data rules
cover everything it sends.

**When it is checked.** Loading a task reads only the task file, so a missing
workload, a parameter that does not fit the workload's schema, or a placeholder
with no value cannot be refused there. `queue add` refuses them. The selector
renders the prompt before dispatch and parks a task that does not render
`deferred` with `workload_unresolved` and the reason; it is released when the
workload or the task changes.

**Versions.** A workload's version is bound per run, not per task. A fresh
dispatch renders the workload's current version, and the run record names it. A
resume (ADR-0005) keeps the rendered prompt and the version of the run that made
the session, because the conversation already holds those instructions. A git
`ref` is resolved to a commit at each fresh dispatch and recorded; a resume works
in the tree that attempt made. Editing a template therefore changes every pending
task's next fresh run at once, which is the point, and the records say which runs
used which version.

### 3. Context items are resolved where the worker runs

- **`artifact`.** A file or directory under the queue, named by its path template.
  At dispatch the runner resolves the path, computes the SHA-256 of the content,
  and records the digest in the run record; the worker reads that content, and the
  digest proves which inputs a result came from.
  - **On the supervisor's host** the runner builds a per-task read-only view: a
    directory holding exactly the task's artifacts, given to the worker's user. The
    worker's user is not given the queue directory, so a worker reads its own
    task's inputs and nothing else.
  - **On another host** the agent fetches each artifact by digest from the
    supervisor (ADR-0048 §5), verifies it, and builds the same per-task view from
    its cache.
- **`git`.** A repository at a ref. `mode` says how the worker gets a tree:
  `worktree` (a linked worktree of the operator's checkout, today's behaviour,
  allowed only when the worker runs as the operator on the operator's host),
  `clone` (a clone the worker's user owns, from a mirror the agent keeps), or
  `worktree-or-clone`. The runner makes the tree, so the queue's pre-dispatch hook
  no longer has to.
- **No shared writable space.** Results come back as a pushed branch, as files the
  runner copies into `reports/<task id>/`, and as sidecar requests relayed by the
  supervisor. Nothing a worker writes is read by another worker, so a worker
  cannot plant a file for the next.

**Retention.** The supervisor's store keeps an artifact's content while a pending
or in-flight task names it, and for `[workloads].artifact_retention_days`
(default 30) after the last run that read it. After that the run record keeps the
digest and the path; a later run resolves the path again and records the new
digest. An agent's cache is bounded by `[agent].cache_max_gb` and evicts the least
recently used content.

### 4. Data rules decide which providers may see a task's inputs

A **provider** is the operator of the service a backend sends the prompt and the
inputs to, defined per backend and never per model: `claude` is `anthropic`,
`agy` is `google` whatever model it serves (including Claude models through its
3p pool, whose traffic still goes to Google first), and an `openai` endpoint names
its own (`on-premises` for marie and irene).

A **data rule** is a name in the queue's configuration with the providers it
allows:

```toml
[data_rules.public-code]
providers = ["anthropic", "google", "on-premises"]

[data_rules.pmc-open-access]
providers = ["anthropic", "google", "on-premises"]

[data_rules.licensed-pdf]
providers = ["anthropic", "google", "on-premises"]

# The three rules above allow the same providers today; they are separate so
# that one can change without touching the others.

[data_rules.confidential]      # for example, a sponsor's unpublished report
providers = ["on-premises"]
```

- An account is eligible for a task only when every rule on every input allows the
  account's provider. Otherwise it is `data_rule_refused`, naming the rule and the
  input.
- A task's prompt is an input too: a workload's template takes the workload's
  `prompt_data_rules`, and a task with a plain `Task.prompt` takes
  `Task.data_rules`, or the queue's default.
- `[queue].default_data_rule` applies to every input and prompt with no rule. When
  it is unset, the default allows `anthropic` only, which is where every task went
  before backends existed. So nothing reaches a new provider until the operator
  says it may.

### 5. Inputs can be produced by preparation steps

A Docling extraction, a parsed table or a paper's metadata is often derived from
another input. A context item may name a **preparation workload**
(`from_workload = "docling-extract"`) whose output is the artifact. When the
artifact is missing, the runner runs that workload first, and the task waits for
it as it waits for a `depends_on` task (ADR-0036). Tasks that need the same
derived input share one preparation run.

### 6. The output contract is checked by the runner

ADR-0020's artifact rule, ADR-0032's push rule and `deliverable_paths` become
parts of a contract each workload states, checked the same way for every
workload:

- **branch**: the supervisor checks the remote, not the worker's word, that the
  branch exists and that its head is a commit this attempt produced (ADR-0048 §6
  says how an attempt's commit is told apart);
- **files**: the paths, in that commit;
- **check**: an optional script, run where the worker ran, as the worker's user and
  inside the same isolation, never on the supervisor's host as the operator,
  because it reads a tree the worker wrote. Its exit status and output go into the
  run record.

### 7. Converting the existing queue

`queue import-workload` matches tasks against a workload's template, extracts their
parameters, and rewrites a task only when the workload form renders back to the
same prompt, character for character. A task that does not match is left as it is
and listed. No task's instructions change in the conversion.

## Consequences

- Changing the extraction instructions is one edit and a version bump.
- A task can run as another user and on another host, because nothing in it is a
  path on the supervisor's host.
- "Complete" is stated per workload and checked the same way for all of them; the
  queue's post-dispatch hook keeps only what is queue-specific.
- The store holds copies of the queue's inputs, bounded by content addressing and
  the retention window.
- A data rule can stop a task from running anywhere. `account list` and the
  dispatch log name the rule.

## Alternatives considered

- **Full prompts with includes.** Shares text, but leaves the paths, the context
  and the contract in every task.
- **A shared writable directory for all workers.** Any worker could write what
  another reads or runs, undoing ADR-0045's per-user isolation.
- **A network filesystem.** Paths stay one host's layout and every host sees every
  file; fetching by digest gives a worker only its inputs and records which.

## Rollout

1. Workload definitions, `Task.workload`, `Task.parameters`, rendering, version
   binding and the output contract, for workers on the supervisor's host, with
   per-task views of artifacts read in place.
2. Providers and data rules, with ADR-0046's tiers.
3. Git context modes, replacing the worktree logic in the queue's hook.
4. `queue import-workload` for the nlmixr2lib queue.
5. Artifact fetching by digest, with ADR-0048's remote agents.
6. Preparation steps.
