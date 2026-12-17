# ADR-0047: A task is a workload and its parameters; a workload is a template, a context bundle and an output contract

- **Date:** 2026-12-17
- **Status:** proposed
- **Related:** ADR-0013 (pre- and post-dispatch hooks), ADR-0020 (complete only
  with an output artifact), ADR-0023 (`working_dir_template`), ADR-0030 (readiness
  gates), ADR-0032 (unpushed-commit evidence), ADR-0045 (backends, capabilities),
  ADR-0046 (tiers), ADR-0048 (agents on other hosts)

## Context

The runner's one queue extracts population PK models from papers into nlmixr2lib.
Nothing in the runner is specific to that, but the task format makes every task a
self-contained copy of its instructions:

- **The prompt is a filled-in template.** In a sample of 400 queued tasks
  (2026-12-17), the median prompt is 2,252 characters, 296 of them open with the
  same 120 characters, and two prompts picked at random share 856 of about 2,200
  characters. Each is one of about 23 templates with the paper's author, year,
  PMID, modality, drug, target directory, file name and paths written in. A change
  to the instructions means rewriting thousands of files, and nothing says which
  template a task came from.
- **Context is absolute paths on one host.** The prompt points at
  `/home/bill/gitlab/nlmixr2lib_ingestion/papers/PMID_…/…_pmc.xml`, and the
  `working_dir` is a linked worktree of `/home/bill/github/nlmixr2/nlmixr2lib`.
  A worker running as another user (ADR-0045 requires one for `agy`) cannot read
  the paths, a worker on another host (ADR-0048) does not have them, and the
  worktree is refused for `agy` because it is a way into the operator's repository.
- **What counts as done is spread out.** ADR-0020 (an output artifact), ADR-0032
  (no unpushed commits), `deliverable_paths`, and the queue's post-dispatch hook
  each check part of it. A different kind of work would need another hook.
- **Data rules are absent.** A licensed PDF goes wherever its task is dispatched.
  With one provider that was a fixed decision; with tiers (ADR-0046) it is made
  per dispatch.

The operator asked for a general form: work that shares a prompt and context (a
PDF, its Docling extraction, code from a repository, the skills, and other inputs)
should be one definition, and the runner should handle any such workload.

## Decision

### 1. A workload is a named definition in the queue

A workload is a directory in the queue, `workloads/<name>/`, holding a
`workload.toml` and the files it names. It has four parts.

```toml
# workloads/extract-model/workload.toml
version = 3
prompt = "prompt.md"          # a template; {paper.first_author}, {paper.pmid}, ...
tier = "strong"               # ADR-0046; a task may ask for another
effort = "high"
skills = ["extract-literature-model", "agent-stop-and-ask", "agent-bash-patterns"]
needs_capabilities = ["git_guard", "skills"]

[parameters]                  # what each task supplies, validated when the task loads
paper = { type = "paper" }    # resolves the inputs below from the paper's id
target_subdir = { type = "string", choices = ["specificDrugs", "..."] }

[[context]]
name = "repo"
kind = "git"
url = "git@github.com:nlmixr2/nlmixr2lib.git"
ref = "origin/main"
mode = "worktree-or-clone"    # §3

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

[output]
branch = "claude/{task.id}"   # pushed, and holds a commit the task made
files = ["inst/modeldb/{target_subdir}/*.R"]
reports = true                # reports/<task id>/ may be written
sidecar = true                # the stop-and-ask protocol is available
check = "checks/extract-model.sh"   # optional: run on the result, exit 0 to accept
```

1. **Prompt template.** The worker's prompt is the template with the task's
   parameters and the context's resolved locations filled in. A placeholder with
   no value is an error when the task loads, not an empty string at dispatch.
2. **Context bundle.** The inputs, each named, so the template refers to
   `{context.pmc_xml.path}` and the runner decides where that is on the worker's
   host (§2, §3).
3. **Requirements.** Tier and effort (ADR-0046), skills, capabilities
   (ADR-0045 §8), and the data rules the inputs carry (§4).
4. **Output contract.** What the run must leave for the runner to call it
   complete: the branch, the files, the reports, and an optional check script.
   ADR-0020's artifact rule, ADR-0032's push rule and `deliverable_paths` become
   parts of a contract that each workload states, instead of rules every task
   gets.

**The workload has a version.** A task records the workload version it was made
with, and the run record records the version that ran. Editing the template
changes every pending task of that workload at once, which is the point; the
version says which runs used which instructions.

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
(today's form, which every existing task keeps). A task has either a `workload`
or a `prompt`, not both. A task may override the workload's tier, effort and time
caps; it may not add inputs the workload does not declare, so the workload's data
rules cover everything the task sends.

### 3. Context items are resolved where the worker runs

- **`artifact`**: a file or directory in the queue's store, addressed by the
  SHA-256 of its content. The runner records each task's artifact digests when
  the task is dispatched, so a re-run reads the same inputs and a result names
  the exact inputs it came from. On the supervisor's own host an artifact is read
  in place (the queue directory, given to the worker's user read-only). On
  another host the agent fetches it by digest from the supervisor and caches it
  (ADR-0048). This is the shared space: readable by every worker, and written
  only by the operator and the runner.
- **`git`**: a repository at a ref. `mode` says how the worker gets a tree:
  `worktree` (a linked worktree of the operator's checkout, today's behaviour,
  allowed only for a worker running as the operator on the same host), `clone`
  (a clone the worker's user owns, from a mirror the agent keeps and the remote),
  or `worktree-or-clone` (a worktree when allowed, a clone otherwise). The runner
  makes the tree; the queue's pre-dispatch hook no longer has to.
- **Outputs never go into a shared space.** Results come back as a pushed branch,
  as files the agent uploads to `reports/<task id>/`, and as sidecar requests
  relayed by the supervisor. Nothing several users or hosts can write is read by
  another worker, so a worker cannot plant a file for the next one.

### 4. Data rules decide which providers may see a task's inputs

A **data rule** is a name in the queue's configuration with the providers it
allows:

```toml
[data_rules.pmc-open-access]
providers = ["anthropic", "google", "on-premises"]

[data_rules.licensed-pdf]
providers = ["anthropic", "on-premises"]
```

Each backend's account names its provider. A task is eligible for an account only
when every data rule of every input allows the account's provider. Eligibility
fails with `data_rule_refused`, naming the rule and the input. An input with no
rule allows no provider until the queue gives it one (`[queue].default_data_rule`):
a forgotten rule keeps data in, rather than letting it out. This lands with or
before ADR-0046's tiers.

### 5. Inputs are prepared by preparation steps, not by hand

A Docling extraction, a parsed table or a paper's metadata is often derived from
another input. A workload may name a **preparation step**: another workload whose
output is an artifact (`kind = "artifact"`, `from_workload = "docling-extract"`).
The runner runs it first when its output is not yet in the store, and the task
waits for it as it waits for `depends_on` today (ADR-0030). Many tasks that need
the same paper's extraction share one preparation run, because the artifact is
addressed by content.

### 6. Conversion of the existing queue

`queue import-workload` reads tasks that were filled in from a template, matches
each against a workload's template with its parameters extracted, and writes the
workload form only where the result renders back to the same prompt, character
for character. A task that does not match is left as it is and listed. Nothing is
converted without a rendered-equal check, so no task's instructions change in the
conversion.

## Consequences

- Changing the extraction instructions is one edit and a version bump, not a
  rewrite of thousands of task files.
- A task can run as another user and on another host, because nothing in it is an
  absolute path on the supervisor's host.
- What "complete" means is stated per workload, and the runner checks it the same
  way for every workload; the queue's post-dispatch hook keeps only what is truly
  queue-specific.
- The artifact store holds copies of the queue's inputs. Content addressing keeps
  one copy per distinct file; a retention rule (artifacts no pending task or run
  record names) bounds it.
- The data rules can stop a task from running anywhere; `account list` and the
  dispatch log name the rule, so the operator sees why.

## Alternatives considered

- **Keep full prompts and add includes.** An include shares text, but leaves the
  paths, the context and the contract in each task.
- **A shared writable directory for every worker.** Simple, but any worker could
  write what another reads or runs, which undoes the per-user isolation of
  ADR-0045 and is unsafe across hosts.
- **Fetch inputs by path over a network filesystem.** Paths would still be one
  host's layout, and a network filesystem gives every host every file; fetching
  by digest gives each worker only its task's inputs and proves which ones it
  used.

## Rollout

1. Workload definitions, `Task.workload` and `Task.parameters`, template
   rendering, and the output contract, for workers on the supervisor's host
   (artifacts read in place).
2. Data rules, with ADR-0046's tiers.
3. Git context modes, replacing the worktree logic in the queue's hook.
4. `queue import-workload` for the nlmixr2lib queue.
5. Content-addressed artifacts fetched by remote agents, with ADR-0048.
6. Preparation steps.
