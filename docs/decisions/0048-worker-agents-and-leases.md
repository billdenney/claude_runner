# ADR-0048: Workers run under an agent on each host that pulls tasks on renewable leases

- **Date:** 2026-12-17
- **Status:** proposed (revisit by 2027-03-31)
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
supervisor's behalf: its preshared key (§4), and the push credentials for the
outputs (§6). So it does **not** run as the user its workers run as: a worker could read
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
  `lease_ttl_s` (default 900, fifteen minutes) later. The agent times from a monotonic clock started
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

**Why fifteen minutes.** The TTL is how long work in progress outlives a gap in
the link, and the gaps that matter are restarts: of the supervisor, of the agent,
and of a worker host. Fifteen minutes covers a host's reboot (§7), so the work is
still the agent's when it comes back. The cost is the other side of the same
number: a host that never comes back holds its tasks for about sixteen minutes
(TTL plus grace) before they are granted elsewhere. It is a setting.

**A supervisor restart or outage.** No renewal is acknowledged while the
supervisor is unreachable, and the agent stops its workers at `lease_ttl_s`
minus the margin. A supervisor that comes back sooner loses nothing: it reloads
the lease table and, before granting anything, gives every unexpired lease a fresh
TTL from its restart, since nothing could have been granted again while it was
down. Today's `KillMode=process` (ADR-0025) lets workers outlive an outage of any
length; under leases an outage longer than the TTL loses the work in progress,
which is retried.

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

### 4. Transport: HTTPS, with a preshared key per agent

The agent is always the client, so it works from any host that can reach the
supervisor, behind NAT included, and the supervisor opens no connection to a
host. One transport serves every agent, on the supervisor's host and off it.

- **Requests.** The protocol is a small versioned HTTP API (`/v1/...`, JSON
  bodies): `hello`, `lease` (ask for work; a long poll that returns a grant or
  nothing after about 30 s), `renew` (all of an agent's leases, with the events
  since the last call), `result`, `push`, and artifact and report transfers. What
  the supervisor has to say to an agent (a sidecar answer, `cap_reached`, a task
  cancelled by the operator) rides on the response to the next `renew`, so it
  arrives within one renewal interval.
- **TLS.** The supervisor serves HTTPS on a configured address and port with its
  own certificate, which may be self-signed. Each agent pins it (the certificate
  file or its SHA-256 fingerprint in the agent's configuration), so the agent
  never sends its key to anything else.
- **The preshared key.** Each agent has its own random key, at least 256 bits,
  sent as `Authorization: Bearer` on every request. On the agent's host it is a
  file readable only by the agent user; worker users cannot read it. On the
  supervisor, `[[agents]]` names the file holding each agent's key, readable only
  by the operator, so no key is in the settings TOML. An entry may list two keys,
  so a key is rotated by adding the new one, moving the agent to it, and removing
  the old one. A request with no valid key gets `401` and nothing else.
- **What a key allows.** A key authenticates an agent, and the agent's
  `[[agents]]` entry says which accounts it serves. **An account belongs to exactly
  one agent**: two entries that list one account are refused when the settings
  load. An agent can ask for work, renew, and report only for its own accounts and
  leases, and every lease message still carries the lease's token (§2).

`claude-task-runner agent-key new <agent>` writes a new key to both files when the
agent is on the supervisor's host, and prints it once for copying to another host
otherwise.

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

### 7. Restarts: the agent gets its work back

Each agent keeps a journal on its host, on persistent storage (under
`/var/lib`, never a tmpfs `/tmp`): the leases it holds, and for each, the token,
the workspace, the session id and the worker's PID and start time. Workers run in
their own systemd scope, so stopping or upgrading the agent does not stop them.

- **An agent restart.** The agent reads its journal and checks each PID against
  its start time. A worker still running is kept: the agent presents its lease on
  `hello` and goes on renewing it. This is ADR-0025's adoption, done on the host
  that owns the processes instead of across users and hosts.
- **A host reboot.** The workers are gone, but their leases are not, for up to the
  TTL. On `hello` the agent presents each journal lease whose worker is gone and
  asks to **restart** it. The supervisor, if the lease is still current, keeps the
  task with this agent: it issues a new token (so anything still in flight under
  the old one is rejected), records the restart as an interrupted run, not a
  failure, and the agent starts a worker on the same workspace. The worker resumes
  the session (ADR-0005) when its transcript survived on the host, and otherwise
  starts fresh on the workspace as the last run left it.
- **An agent that lost its journal.** On `hello` the supervisor lists the leases it
  holds for this agent. The agent restarts each one it can (the workspace is still
  on disk) and releases the rest, which go back to the queue at once instead of
  waiting for the TTL.
- **A lease that expired meanwhile.** It is gone; the agent's restart request gets
  `stale_lease`, and the agent removes the workspace. The task was retried
  elsewhere after the grace.

So a worker host that reboots within the TTL gets its own work back before it is
given anything new: on `hello`, its current leases are settled first, and only
then does `lease` grant new work.

## Consequences

- The supervisor needs no `sudo` and no longer checks, kills or adopts processes.
- A task never has two live workers: the agent stops a worker before the
  supervisor's deadline, the supervisor waits a grace before granting again, every
  message is fenced, and only the agent pushes.
- Workers can run on any host that can reach the supervisor's HTTPS port,
  including behind NAT. Adding a host is an agent install, a key and an
  `[[agents]]` entry; no SSH setup.
- A worker host that reboots within the TTL resumes its own work.
- A worker user can read neither the agent's key nor the push credentials.
- The cost: a second long-running process (and an agent user) per isolated
  account and host, a protocol to version, and a migration that replaces the most
  intricate part of the runner. The supervisor now listens on a network port, so
  its certificate and the agents' keys are credentials to protect and rotate.
  Workers no longer outlive a supervisor outage longer than the TTL, and a dead
  host's tasks wait about sixteen minutes before they are granted again.

## Alternatives considered

- **The supervisor pushes tasks to agents.** It would need every agent reachable
  on a port, and it would decide capacity for hosts it cannot see.
- **A remote-spawn helper over SSH, keeping today's model.** It keeps PID-based
  liveness, the part that fails, and cannot tell a slow link from a dead worker.
- **SSH (`ssh <supervisor> claude-task-runner agent-link`).** No port to open and
  no certificate, but every agent needs an SSH account on the supervisor's host, a
  restricted key and host-key management, which is more to set up per host than a
  key file.
- **TLS client certificates per agent.** Stronger than a bearer key, but needs a
  small certificate authority and issuing a certificate per agent; a pinned server
  certificate and a per-agent key give the same protection on this network.
- **A Unix socket on the supervisor's host.** A second transport to build and test
  for what HTTPS on the loopback address already does.
- **A short TTL (two to ten minutes).** Finds a dead host sooner, but a reboot
  then loses the host's work.
- **A job-queue service (Redis, a broker).** An infrastructure dependency for what
  one supervisor and a lease table already do, and the state would live in two
  places.
- **The agent runs as the worker user.** Simpler, but the worker could read the
  agent's key and push credentials, which undoes ADR-0045 §8's isolation.
- **No kill at expiry; the supervisor only ignores late results.** Two workers
  could run the same task and push to the same branch.

## Rollout

1. The HTTPS API, `claude-task-runner agent` and `agent-key`, leases with
   renewal, expiry, grace and fencing, the agent journal and restarts, and
   agent-side pushes, for the `agy` accounts on picasso. The workspace comes from
   the queue's pre-dispatch hook and artifacts are read in place (ADR-0047 rollout
   1), so this phase does not wait for remote artifact fetching.
2. The operator's `claude` accounts move to a local agent; direct spawn, adoption
   across users and the PID reaper are retired in one change.
3. Agents on other hosts, with artifact fetching (ADR-0047 rollout 5).
