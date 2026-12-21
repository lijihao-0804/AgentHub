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
