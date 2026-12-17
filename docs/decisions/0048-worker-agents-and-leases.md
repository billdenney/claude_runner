# ADR-0048: Workers run under an agent on each host that pulls tasks on renewable leases

- **Date:** 2026-12-17
- **Status:** proposed
- **Related:** ADR-0005 (resume), ADR-0024 (session affinity), ADR-0025
  (restart-survivable workers, and its amendments: the silent-worker park and the
  per-task state lock), ADR-0035 (per-account caps), ADR-0037 (time caps on a
  tick, and its amendment of 2026-12-14), ADR-0038 (a reading may have no
  five-hour window), ADR-0045 (backends; §8 an `agy` worker runs as its own Linux
  user), ADR-0046 (tiers), ADR-0047 (workloads, artifacts, data rules, output
  contract)

## Context

The supervisor starts every worker itself, on its own host, as a child process or
through `sudo -n -u <linux_user>`. What it knows about a worker comes from that:
the PID, `/proc`, the process group, the exit status, and files the worker writes.
Three needs no longer fit.

- **Other users.** An `agy` worker runs as its own Linux user (ADR-0045 §8). The
  supervisor reaches it through a sudoers rule and checks, kills and reaps it by
  PID across that boundary.
- **Other hosts.** The operator's request (2026-12-17) is to run workers on more
  machines than the supervisor's (picasso). A PID means nothing on another host,
  and the supervisor cannot fork there.
- **Liveness inferred from processes and shared files is intricate.** ADR-0025's
  adoption, the dispatcher-alive monitor, the silent-worker park and the per-task
  state lock exist because several writers infer a worker's state from processes
  and files. ADR-0037's amendment of 2026-12-14 records a finished run that was
  lost when its record was slow and the reaper read the silence as a hung worker.

The operator chose (2026-12-17) that agents pull work rather than the supervisor
push it, and that a lease is renewed for as long as its job is working.

## Decision

### 1. An agent on each host runs the workers, as a user apart from them

`claude-task-runner agent` is a long-running process on each worker host. It
holds the host's connection to the supervisor and the credentials that act on the
supervisor's behalf: the link's key, and the push credentials for the outputs
(§6). So it does **not** run as the user its workers run as: a worker could read
anything its own user can read, the agent's key included.

- For an isolated account (every `agy` account, ADR-0045 §8, and every account on
  another host) the host has an agent user (`agy-agent`) and a worker user
  (`agy-worker`). The agent starts workers as the worker user through a sudoers
  rule on that host, from the agent user to the worker user only. The supervisor
  holds no sudoers rule at all.
- For the operator's own `claude` accounts on picasso, the agent and its workers
  run as the operator, as the workers do today. They share one user and so one
  trust level, which is today's arrangement, not a new exposure.

An agent:

1. **connects to the supervisor** (§4), names itself, and states the accounts it
   serves and its free slots;
2. **reports each account's usage reading** (the credentials live on its host);
3. **asks for work** when it has a free slot, and receives a task on a lease (§2);
4. **prepares the workspace** (ADR-0047 §3), runs the queue's pre-dispatch hook,
   and starts the worker through its backend;
5. **forwards the worker's events** and **renews the lease** while the worker runs;
6. **sends the result**: the outcome, token usage, the output-contract evidence,
   the reports and logs; and pushes the branch (§6).

Only the supervisor writes the queue's state. An agent never reads or writes
`state/`. The supervisor keeps the throttle, the per-account caps (ADR-0035) and
the pause markers: it grants a lease only when the account may take a task, and an
agent's free slots only bound what it asks for.

### 2. A lease lives while the worker lives

The supervisor grants a task to one agent as a **lease**: the task, its attempt, a
**token** unique to the grant, the account, and a TTL. The lease table is part of
the supervisor's persisted state, written under the per-task state lock.

- **Renewal.** The agent renews every lease it holds every `renew_interval_s`
  (default 30), in one message per agent, for as long as the worker process exists.
  The supervisor acknowledges each renewal.
- **Time on each side.** Neither side compares the other's clock. The supervisor
  times a lease from its own receipt of the last renewal: it expires
  `lease_ttl_s` (default 600) later. The agent times from a monotonic clock started
  when it sent the last renewal the supervisor acknowledged, and **kills the worker
  at `lease_ttl_s - kill_margin_s`** (default margin 60) if no later renewal has
  been acknowledged. Since the agent sent that renewal before the supervisor
  received it, the agent's deadline always falls before the supervisor's.
- **Regrant only after a grace.** An expired lease is not granted again until
  `regrant_grace_s` later (default 60, at least `kill_margin_s` plus the longest
  stop the backend needs; ADR-0025 notes up to about 7 s, longer through `sudo`).
  The agent reports `worker_stopped` when it has stopped a worker. A worker it
  could not stop (`TerminateFailed`) is reported, and the task is held, not
  granted again, until the agent reports it gone or the operator releases it.
- **The fencing token.** The supervisor accepts a renewal, an event, a result or a
  push report only with the current token of the task's current attempt, and
  rejects anything else (`stale_lease`), logging what it rejected. This is
  ADR-0025's attempt matching applied to every message.
- **Caps.** Renewal keeps a lease alive, not a task. At a duration or token cap
  (`[task_caps]`, `max_duration_s_override`, `max_tokens_override`) the supervisor
  refuses the next renewal with `cap_reached`, and the agent stops the worker.

**What the TTL trades.** While the supervisor is unreachable, from a partition or
a supervisor restart, no renewal is acknowledged, and after `lease_ttl_s` minus
the margin every worker of that agent is stopped. Today's `KillMode=process`
(ADR-0025) lets workers outlive any supervisor outage. A supervisor restart is
covered: the supervisor reloads the lease table and, before granting anything,
gives every unexpired lease a fresh TTL from its restart, since nothing could have
been granted again while it was down. An outage longer than the TTL, at the
default ten minutes, loses the work in progress, which is retried. A longer TTL
keeps work through longer outages and finds a dead host more slowly; it is a
setting, and the default is chosen for a supervisor that restarts in seconds.

### 3. Signs of life and progress

Two signs of life replace the dispatcher-alive tick:

- **The lease** says the worker process exists and its agent is alive. An
  acknowledged renewal counts as the tick from the dispatcher-alive monitor counts
  today (ADR-0037): while renewals arrive, a worker that is silent in its log
  (a long build, a long Bash call) is healthy, as now.
- **The events** the agent forwards (the worker's stream and log tick) are the
  progress signal. The stuck-loop checks and the caps apply to them, on the
  supervisor, as now.

A worker whose renewals stop is handled by lease expiry, not by the silent-worker
park. The park (`possibly_hung`, ADR-0025's amendment) remains for what only it
can see: an agent that renews but whose worker shows no progress past the caps.
A finished worker's result arrives as one message on a live lease, so the 2026-12-14
case (a gone worker whose record is not yet written) has no window in which to
happen.

### 4. Transport: one protocol, chosen per host

Length-prefixed JSON messages over one bidirectional stream, versioned
(`protocol = 1` in the hello), the agent always the side that connects.

- **Same host:** a Unix socket under the queue's runtime directory, owned by the
  operator, with a group that only agent users belong to. Worker users are not in
  it, so a worker cannot reach the socket.
- **Another host, default:** the agent runs
  `ssh <supervisor host> claude-task-runner agent-link --queue <dir>` and speaks
  the protocol over the SSH channel. The key is restricted on the supervisor's
  side (`command="claude-task-runner agent-link --agent <name>"`), so it opens
  that channel and nothing else, and it belongs to the agent user, which the
  worker user cannot read.
- **Another host, alternative:** TLS over TCP with a client certificate per agent.
  The supervisor never listens without client authentication.

Agents are declared on the supervisor (`[[agents]]`: name, the accounts it may
serve, how it authenticates). **An account belongs to exactly one agent**: two
entries that list one account are refused when the settings load. An agent may
claim only its own accounts.

### 5. Artifacts, outputs, usage and sessions travel over the link

- **Artifacts:** fetched by digest and verified (ADR-0047 §3).
- **Reports and logs:** uploaded; the supervisor writes them under the queue.
- **Sidecar requests:** relayed; the supervisor writes the request file and
  sends the answer back on the lease.
- **Usage:** each agent reports its accounts' readings. An account whose agent is
  not connected has no reading, which the throttle already handles (ADR-0038):
  nothing is granted on it until a reading arrives.
- **Sessions:** a session's transcript lives on the agent's host. Session
  affinity (ADR-0024) is to the account, and an account belongs to one agent, so
  a resume (ADR-0005) goes back to the host that holds the transcript, on the
  model that made it (ADR-0046 §4).

### 6. Only the agent pushes, and only on a live lease

A worker that pushed its own branch could push after its lease expired, and the
supervisor could then count that commit as a later attempt's evidence. So the
worker commits, and the **agent pushes**: the worker user holds no push
credentials; the agent user does. After the worker exits, the agent renews the
lease, pushes the branch, and reports the pushed commit with the lease's token.
The supervisor accepts the push only on the current token and checks the remote
(ADR-0047 §6): the branch head is the reported commit, and the commit is a
descendant of the commit the attempt started from (recorded at the grant). A
stopped worker cannot push, and a stale report is rejected.

This changes the worker's instructions: skills that end with `git push` (the
extraction skill) end with a commit instead, and the agent reports a run with
unpushed work as the push's outcome, not the worker's.

### 7. Agent restarts keep their workers

Each agent keeps a journal on its host (the leases it holds, each worker's PID,
start time and token). Workers run in their own systemd scope, so stopping or
upgrading the agent does not stop them. A restarted agent reads its journal,
checks each PID against its start time, and presents its leases on reconnect;
those the supervisor still holds continue, and the rest are stopped. This is
ADR-0025's adoption, done on the host that owns the processes instead of across
users and hosts.

## Consequences

- The supervisor needs no `sudo` and no longer checks, kills or adopts processes.
- A task never has two live workers: the agent stops a worker before the
  supervisor's deadline, the supervisor waits a grace before granting again, every
  message is fenced, and only the agent pushes.
- Workers can run on any host that can reach the supervisor, including behind NAT.
- A worker user can reach neither the link nor the push credentials.
- The cost: a second long-running process (and an agent user) per isolated
  account and host, a protocol to version, and a migration that replaces the most
  intricate part of the runner. Workers no longer outlive a supervisor outage
  longer than the TTL.

## Alternatives considered

- **The supervisor pushes tasks to agents.** It would need every agent reachable
  on a port, and it would decide capacity for hosts it cannot see.
- **A remote-spawn helper over SSH, keeping today's model.** It keeps PID-based
  liveness, the part that fails, and cannot tell a slow link from a dead worker.
- **A job-queue service (Redis, a broker).** An infrastructure dependency for what
  one supervisor and a lease table already do, and the state would live in two
  places.
- **The agent runs as the worker user.** Simpler, but the worker could read the
  agent's key and push credentials, which undoes ADR-0045 §8's isolation.
- **No kill at expiry; the supervisor only ignores late results.** Two workers
  could run the same task and push to the same branch.

## Rollout

1. The protocol, `claude-task-runner agent` over the Unix socket, leases with
   renewal, expiry, grace and fencing, the agent journal, and agent-side pushes,
   for the `agy` accounts on picasso. The workspace comes from the queue's
   pre-dispatch hook and artifacts are read in place (ADR-0047 rollout 1), so this
   phase does not wait for remote artifact fetching.
2. The operator's `claude` accounts move to a local agent; direct spawn, adoption
   across users and the PID reaper are retired in one change.
3. `agent-link` over SSH, remote agents, and artifact fetching (ADR-0047 rollout
   5).
4. TLS transport, if a host needs it.
