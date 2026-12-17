# ADR-0048: Workers run under an agent on each host that pulls tasks on renewable leases

- **Date:** 2026-12-17
- **Status:** proposed
- **Related:** ADR-0025 (restart-survivable workers and its amendments: the
  silent-worker park and the state lock), ADR-0035 (per-account caps), ADR-0037
  (time caps on a tick), ADR-0045 (backends; an `agy` worker runs as its own
  Linux user), ADR-0046 (tiers), ADR-0047 (workloads, artifacts and data rules)

## Context

The supervisor starts every worker itself, on its own host, as a child process or
through `sudo -n -u <linux_user>`. Everything it knows about a worker comes from
that: the PID, `/proc`, the process group, the exit status, and the files the
worker writes. Three needs no longer fit.

- **Other users.** An `agy` worker must run as its own Linux user (ADR-0045 §8).
  The supervisor reaches it through a sudoers rule, and checks, kills and reaps it
  by PID across that boundary.
- **Other hosts.** The operator wants to run workers on more machines than the
  supervisor's (picasso), for more accounts and for the on-premises model servers.
  A PID means nothing on another host, and the supervisor cannot fork there.
- **Liveness by PID is fragile even on one host.** ADR-0025 and its amendments
  (adoption after a restart, the dispatcher-alive monitor, the silent-worker park,
  the per-task state lock) exist because the supervisor infers a worker's state
  from processes and files that several writers touch. The run that was lost on
  2026-12-09 was such a case: the worker had finished, its record was slow, and
  the reaper read the silence as a hung worker.

The operator agreed that the agent should pull work rather than the supervisor
push it, and noted that a lease must be renewed for as long as its job is
incomplete and still working.

## Decision

### 1. An agent on each host runs the workers

`claude-task-runner agent` is a long-running process on each worker host. It runs
as the Linux user of the accounts it serves (one agent per user and host): an
`agy-worker` agent on picasso serves the `agy` accounts, the operator's own agent
serves the `claude` accounts, and an agent on another host serves that host's
accounts. The supervisor never starts a worker or runs anything as another user;
the sudoers rule of ADR-0045 goes away.

An agent:

1. **connects to the supervisor** (§4) and says who it is, which accounts it
   serves (with their backends, providers and tier rows), and its free slots;
2. **reports each account's usage reading**, since the account's credentials are
   on its host;
3. **asks for work** when it has a free slot, and receives a task on a lease (§2);
4. **prepares the workspace** (ADR-0047 §3: fetches artifacts by digest, makes the
   git tree), runs the queue's pre-dispatch hook, and starts the worker through
   its backend;
5. **forwards the worker's events** (the stream the backend parses, heartbeats,
   sidecar requests) and **renews the lease** while the worker runs;
6. **sends the result**: the run outcome, token usage, the output contract's
   evidence (ADR-0047 §1), uploaded reports and logs.

Only the supervisor writes the queue's state. An agent never reads or writes
`state/`, so the per-task state lock (ADR-0025's amendment) guards only the
supervisor's own writers.

### 2. A lease is renewed while the worker lives, and expires when it stops

The supervisor grants a task to one agent as a **lease**:

```text
lease = { task_id, attempt, token, account, granted_at, expires_at }
```

- **Renewal.** The agent renews every lease it holds every `renew_interval_s`
  (default 30 s), for as long as the worker process exists. The lease lasts
  `lease_ttl_s` (default 120 s) from each renewal, so up to three renewals can be
  lost before it expires. One renewal message covers every lease the agent holds.
- **Expiry.** A lease that is not renewed expires. The supervisor records the
  attempt as `lease_expired`, with the agent's name and the time of its last
  renewal, and the task is eligible again by the usual retry rules.
- **The agent's rule.** An agent that cannot renew a lease before it expires kills
  that worker, at the expiry time by its own clock minus a margin. So a task never
  has two live workers, even when the supervisor and the agent cannot reach each
  other. This is the one rule that makes leases safe, and it is the agent's, not
  the supervisor's, because only the agent can reach the worker.
- **The fencing token.** `token` is unique per grant. The supervisor accepts a
  renewal, an event or a result only with the current token of that task's
  current attempt, and rejects anything else (`stale_lease`), logging what it
  rejected. This is the attempt-matching of ADR-0025's amendment, applied to every
  message an agent sends.
- **Reconnection.** An agent that loses its connection keeps its workers running
  and reconnects. It presents its leases; each one still unexpired is renewed and
  continues. One already expired has been granted again or failed, and the agent
  kills its worker and discards the result.
- **Caps.** Renewal keeps a lease alive, not a task. The time and token caps
  (ADR-0037, `max_duration_s_override`) bound the run: at a cap the supervisor
  refuses the next renewal with `cap_reached`, and the agent stops the worker as
  it does today.

### 3. Liveness and progress are separate

The lease says the worker **exists**. Whether it is **doing anything** is the
supervisor's reading of the events the agent forwards: the silence threshold
(`heartbeat_silence_alert_s`) and the stuck-loop checks apply to the event stream,
on the supervisor, as they do now. A worker that is alive and silent keeps its
lease and is parked `possibly_hung` by the same rule as today; a worker that has
exited releases its lease with its result. The case of 2026-12-09 cannot recur in
this form: a finished worker's result arrives as one message on a live lease, and
there is no window in which the worker is gone but its record is not written.

### 4. Transport: one protocol, chosen per host

The protocol is length-prefixed JSON messages over one bidirectional stream,
versioned (`protocol = 1` in the hello), with the agent always the side that
connects.

- **Same host:** a Unix socket under the queue's runtime directory, with
  permissions that admit only the users the queue lists as agent users.
- **Another host, default:** the agent runs
  `ssh <supervisor host> claude-task-runner agent-link --queue <dir>` and speaks
  the protocol over the SSH channel. It reuses keys and accounts the operator
  already manages, and opens no port. `agent-link` connects the SSH channel to the
  supervisor's Unix socket and names the SSH key's agent identity.
- **Another host, alternative:** TLS over TCP with a client certificate per agent,
  for hosts where SSH is unsuitable. The supervisor never listens on a port
  without client authentication.

An agent's identity is configured on the supervisor (`[[agents]]`: name, allowed
accounts, the user or key it connects as). An agent may claim only the accounts
its entry allows, so a compromised agent cannot take another host's accounts.

### 5. Artifacts and outputs travel over the same link

An agent fetches a context artifact by digest (ADR-0047 §3) and caches it on its
host, verifying the digest. It uploads reports and logs to the supervisor, which
writes them under the queue. Sidecar requests are messages: the supervisor writes
the request file and relays the answer back on the lease. Git results go to the
remote with the agent user's own credentials (ADR-0045's deploy key), and the
output contract's evidence (the pushed branch, its commit) is checked by the
supervisor against the remote, not taken from the agent's word.

### 6. Migration keeps today's path until the agent path is proven

Phase 1 runs the agent on the supervisor's host over the Unix socket, for the
`agy` accounts only, while the `claude` accounts keep today's direct spawn. Once
the agent path has run the `agy` accounts without a lost or doubled run, the
`claude` accounts move to the operator's own local agent, and the direct spawn,
worker adoption (ADR-0025) and the PID-based reaper are retired in one change.
Remote hosts come after, over SSH.

## Consequences

- The supervisor no longer needs `sudo`, and no longer checks, kills or adopts
  processes by PID. A supervisor restart is a reconnection, not an adoption.
- A task is never run twice at once: the agent's kill-at-expiry rule and the
  fencing token together close the cases where the two sides disagree.
- Workers can run on any host that can reach the supervisor, including behind
  NAT, because the agent connects out.
- The cost is a second long-running process per user and host, a wire protocol to
  version, and a migration that replaces the most intricate part of the runner
  (ADR-0025). Phase 1 limits the risk to the `agy` accounts, which are new.
- A network partition longer than `lease_ttl_s` loses the work in progress of the
  affected tasks: the agent kills them and the supervisor retries them. A longer
  TTL trades that loss against a slower recovery from a dead host; the TTL is a
  setting.

## Alternatives considered

- **The supervisor pushes tasks to agents.** It would need every agent reachable
  on a port, and it would decide capacity for hosts it cannot see. Pulling lets
  each agent take what it can run.
- **Keep spawning, and add a remote-spawn helper over SSH.** It keeps PID-based
  liveness, which is the part that fails, and it cannot tell a slow link from a
  dead worker.
- **A job queue service (Redis, a message broker).** It would add an
  infrastructure dependency for what one supervisor and a lease table already do,
  and the queue's state would live in two places.
- **No kill at expiry; the supervisor only ignores late results.** Two workers
  could then run the same task and push to the same branch, and only one result
  would be kept.

## Rollout

1. The protocol, `claude-task-runner agent` over a Unix socket, leases with
   renewal, expiry and fencing tokens, for the `agy` accounts on picasso.
2. The operator's `claude` accounts move to a local agent; direct spawn, adoption
   and the PID reaper are retired.
3. `agent-link` over SSH, and remote agents with artifact fetching (ADR-0047).
4. TLS transport, if a host needs it.
