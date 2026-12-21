# Rate limiting MCP operations across workers

The default `AGENTHUB_MCP_CONNECTION_QPS=0` disables admission counting. Positive
integers up to 1000 enable it. The default backend `local` counts separately in
each event loop. To share a limit across API, run, reconciliation and evaluation
workers, set both variables consistently in every process.

```text
AGENTHUB_MCP_CONNECTION_QPS=4
AGENTHUB_MCP_CONNECTION_QPS_BACKEND=redis
```

Set `AGENTHUB_REDIS_URL` through deployment secrets. All processes must reach the
same writable Redis database with the same policy. Use a protected, capacity
monitored Redis instance with `noeviction`, a stable clock and permission to
execute EVAL, TIME, ZREMRANGEBYSCORE, ZCARD, ZADD and PEXPIRE. The client also
needs the normal connection and authentication commands for the selected URL.
The script uses one sorted set per workspace and connection under
`agenthub:mcp:qps:v1:*`. It stores timestamps and random admission IDs. The key
expires two seconds after its last grant. No schema migration is required.

## What the limit measures

Each connection test, discovery (including import, comparison or sync), execution
attempt and remote receipt lookup reserves one slot. Pre-dispatch retries reserve
again. Session initialization, transport frames and event streams do not reserve
additional slots. Redis server time defines the rolling interval (now − 1s, now].
The bound applies at admission. Endpoint arrival times can differ due to network
and scheduling delays. The four-call execution concurrency guard and the circuit
breaker remain local to the event loop.

* A full window returns `MCP_RATE_LIMIT`. The management API responds with HTTP
  429. Retry a read after the indicated delay.
* A Redis failure, exhausted pool or timeout returns `MCP_RATE_LIMIT_UNAVAILABLE`
  (HTTP 503 for management). No remote call is made on refusal. Inspect Redis
  availability, latency, permissions and memory. The admission deadline is at most
  750 ms and an earlier tool deadline takes precedence.
* A lost Redis reply may consume a slot. It is never refunded. A refused receipt
  lookup cannot settle an uncertain write. Keep the action in `UNKNOWN_OUTCOME`
  and use reconciliation. Never replay an unconfirmed side effect to test recovery.

## Rollout and verification

Before changing backends, limits or Redis databases, drain callers, wait out
the previous window, restart every worker and verify configuration parity.
Mixed configurations enforce independent limits. Redis state loss, eviction,
failover with lost writes and forward clock jumps can admit an extra burst.
Where a strict bound is required, pause admission during such transitions and
allow a full stable second after recovery before resuming. Do not silently revert
to local counting. Roll back using the same drain procedure.

Run `python -m scripts.run_p0_pg_integrations --stress` from the repository with
the local Docker test images available. The MCP probes use loopback endpoints
and disposable Redis instances. Check aggregate grants over a rolling second,
refusals by error code, receipt uncertainty and actual tool invocations including
idempotency keys. Measure admission latency separately from endpoint latency.
Do not run the outage probes against a shared broker or a deployed service.

## Require approval for a Redis process

To refuse traffic before the first approval, set
`AGENTHUB_MCP_CONNECTION_QPS_BACKEND=redis-guarded` and a positive QPS on
**every** caller. The ordinary `redis` backend ignores readiness. Zero QPS
disables both checks. Use non-cluster Redis 7. In addition to the commands
above, allow GET on `agenthub:mcp:qps:v1:ready` and INFO from Lua. INFO
exposes server metadata, so restrict this permission to trusted clients.
Reserve SET and DEL on the readiness key for operators.

Every guarded admission runs GET and INFO server replication in the same
EVAL as the recovery check and reservation. The server must report
`role:master` and its exact 40-character run_id must match the readiness
string. Missing, malformed, replicated from another process or stale approval,
ACL errors and timeouts return `MCP_RATE_LIMIT_UNAVAILABLE`. The limiter
never writes approval, retries a failed reservation or falls back to local.

1. Keep callers drained and isolate every other writer. Revoke readiness
   with `DEL agenthub:mcp:qps:v1:ready` on the selected writer during a
   planned transition. During recovery also apply the incident procedure
   below. Verify an unapproved probe is refused.
2. After a full stable second since the last possible grant or topology
   change, verify a single primary and read its run_id with `INFO server`
   on a direct operator connection. Confirm `role:master` with
   `INFO replication`. On that same node and database issue
   `SET agenthub:mcp:qps:v1:ready <verified-run-id>` without expiry.
   Recheck identity and role before clearing any incident fence.
3. Confirm a synthetic probe succeeds before resuming callers. Repeat
   approval on Redis restart or replacement. Restarting an application
   worker leaves the approved Redis identity unchanged.

An isolated former primary can retain matching approval. A process can
also regain its former role without changing run_id. Selective window loss
on a still-approved process is undetectable. Keep the old writer isolated,
revoke stale approvals before reuse and never automate approval on reconnect.

## Recovery after promotion or lost state

A disconnected primary and a newly promoted replica with an empty window
can each grant Q calls in the same second. Repeated losses can exceed 2Q.
Ordinary Redis mode cannot detect missing history. Automatic rerouting to an empty
database can therefore violate a strict limit before an operator responds.

For positive Redis limits, the admission script checks a database-wide sorted
set named `agenthub:mcp:qps:v1:recovery` before touching any window. Any member
returns `MCP_RATE_LIMIT_UNAVAILABLE`. An absent set leaves counting unchanged.
Allow the script to read this key. The script keys can occupy different slots,
so use a single writable non-cluster database. Upgrade all callers first.
Older workers, disabled limits and local counters ignore the fence.

1. Block new traffic externally, including background jobs and automatic
   failover routes. Drain outstanding admissions and calls. Isolate the old
   primary from all callers. Keep traffic blocked if isolation is uncertain.
2. Before routing to a writable replacement, use an operator connection to
   that database. Run `ZADD agenthub:mcp:qps:v1:recovery 0 incident-id` with
   a unique opaque ID per incident. Verify positive ZCARD and PTTL of -1.
   Use no expiry. Repeat on any other reachable writer. A restart or lost
   write can erase the fence itself. Recheck after every topology change.
3. Verify a single writer, stable clock, matching policies and a refused
   probe with no endpoint invocation. Wait at least one full stable second
   after the last possible grant or topology change, whichever is later.
4. On the selected writer run `ZREM agenthub:mcp:qps:v1:recovery incident-id`
   for your incident only. Resume only after ZCARD reaches zero and the old
   writer remains isolated. Reconcile unknown writes separately.

To reproduce locally with cached Redis 7 and a loopback synthetic MCP peer,
run in PowerShell from the checkout. The test creates two disposable nodes,
cuts their private replication link, promotes the replica manually and
restarts it without persistence. It does not test physical host failure.

```powershell
$env:AGENTHUB_RUN_MCP_FAILOVER='1'
.venv/Scripts/python.exe -m pytest -qs tests/integration/test_mcp_failover.py tests/unit/test_mcp_shared_admission.py
```

## Protect workspace quotas separately

MCP admission and workspace cost limits have separate keys and time horizons.
Set `"guarded": true` in each protected policy in `AGENTHUB_WORKSPACE_QUOTAS`
on every API and worker. The field defaults to false. Use non-evicting Redis 7
and grant the service GET and INFO as above. Only operators should be able to
set or delete the readiness key, `ah:q1:{workspace_hex}:ready`. Keep the literal
braces around the 32 lowercase hex digits of the workspace UUID.

1. Stop admissions, isolate the old writer, and remove previous approvals.
   Account for active leases, handed-off runs and requests already in flight.
   A valid lease cannot retract a call already sent.
2. Restore or conservatively reconstruct Run and model rate counters, prepaid
   handoffs and daily and monthly spend. If a rolling rate window was lost,
   wait at least 61 seconds after the last possible admission. Waiting does
   not recover a cost ledger. Keep admissions closed if spend is uncertain.
3. On the sole writable primary, verify the role and set the workspace key
   to this process's exact run ID without expiry. Confirm over-limit probes
   are still refused before resuming service. Never approve automatically.

The check covers admission, prepayment, claim, resume and lease renewal. It
detects a new Redis process and a replica. It cannot detect discarded keys,
clock jumps, an old primary promoted again in the same process or a second
independently approved writer. Use external isolation and incident procedures
for every topology change. Run the disposable failover tests with
`python -m scripts.run_p0_pg_integrations --recovery`.
