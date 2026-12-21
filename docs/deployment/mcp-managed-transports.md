# Operating managed MCP connections

See [shared MCP rate limits](mcp-rate-limit.md) for cross-process admission,
failure handling and rollout.

Apply `0090_mcp_context_policy` before deploying the API and workers. Managed
stdio uses the existing immutable endpoint column and needs no additional
migration. Both managed stdio and context signing default to off for new
connections. Keep the deployment environment consistent across API, run and
evaluation workers. Restart each process after changing its environment.

The connection collection is `/api/v1/workspaces/{workspace_id}/mcp-connections`.
Use workspace admin access to create, patch or rotate a connection. Use
`tool_edit` for test, discovery, diff and sync, and `tool_create` for import.
Keep credentials, signing material, raw frames, headers and grant JSON out of
source control, command lines, tickets and logs.

## HTTP and credentials

1. Provision the same protected `AGENTHUB_CREDENTIAL_MASTER_KEY` on every
   process that encrypts or decrypts credentials. Back it up separately.
   Changing it without re-encrypting existing rows breaks decryption.
2. Create a disabled connection with a name, an exact HTTPS endpoint and
   its authentication type. Keep credentials out of the URL. Leave
   `AGENTHUB_MCP_ALLOW_PRIVATE_TARGETS` false in production. A private-target
   exception affects the deployment, not just one connection. The transport
   checks DNS and the connected peer and refuses endpoint changes.
3. Supply credentials through the write-only `secret` field. For `NONE`, omit
   it. For `BEARER`, provide the token. For `OAUTH2`, supply an externally
   issued raw bearer access token over HTTPS. The adapter does not acquire or
   refresh tokens. Do not submit a grant, refresh token, JSON response or
   Authorization prefix. For `CUSTOM_HEADER`, set `auth_header` to a credential
   header such as `X-Api-Key` or `X-Ops-Token`. The name must match
   `X-[a-z0-9-]+-(Key|Token)` case-insensitively, at most 64 characters.
   AgentHub, Forwarded, MCP, Proxy, Original and HTTP prefixes are reserved.
4. Configure optional signing below, then enable the connection. POST
   `/{connection_id}/test` and `/{connection_id}/discover-tools` relative to the
   collection. Rotate credentials before expiry with POST
   `/{connection_id}/rotate-secret`. The next execution resolves the new
   credential. Already dispatched requests may finish. Replacing the endpoint,
   auth type or credential header requires a new connection.

## Signed HTTP context

Inject `AGENTHUB_MCP_CONTEXT_GRANTS` as a protected process environment
variable. The adapter reads it directly. Use a JSON array of objects containing
`workspace_id`, `connection_id`, `endpoint_url`, `audience`, `key_version`,
`fields` and `secret`. Use the exact stored URL including port, path and
trailing slash. Use a high-entropy, independently provisioned signing secret
of at least 32 non-padding characters per key version. Never put this signing
secret in a connection request. Each binding and key version must match once.

PATCH the connection with a complete `context_policy`. For example, this
policy sends only the workspace claim in addition to the binding metadata.

```json
{"context_policy":{"enabled":true,"audience":"ops","key_version":"v2","fields":["workspace_id"]}}
```

The policy fields must be a subset of the deployment grant. Include
`workspace_id` exactly once. Optional fields are `organization_id`, `user_id`
and `research_profile`. Missing optional values are omitted. Test, discovery,
import, diff and sync use the requesting principal. Execution uses the runtime
context. Background receipt lookups can lack a principal. Invalid or ambiguous
grants prevent dispatch.

The receiver must verify the expected destination, audience, workspace,
connection and version. Reconstruct the following string-valued claims from
the headers, omitting absent optional values.

| Claim | Header |
| --- | --- |
| workspace_id | X-AgentHub-Workspace-Id |
| connection_id | X-AgentHub-Context-Connection-Id |
| audience | X-AgentHub-Context-Audience |
| key_version | X-AgentHub-Context-Key-Version |
| organization_id | X-AgentHub-Organization-Id |
| user_id | X-AgentHub-User-Id |
| research_profile | X-AgentHub-Research-Profile |

Serialize sorted keys as compact UTF-8 JSON with no extra spaces. Compare the
lowercase HMAC-SHA256 hex digest against `X-AgentHub-Context-Signature` in
constant time. This authenticates context only. It provides no request-body
binding, freshness or replay protection. Use HTTPS and separate authorization.

For rotation, provision the new version on both ends, patch the policy,
verify discovery and retire the old version after draining in-flight work.
Disable with `{"context_policy":{"enabled":false}}`. Legacy rows with a null
policy can still use the literature-only execution binding via
`AGENTHUB_MCP_CONTEXT_TRUSTED_CONNECTION_ID`,
`AGENTHUB_MCP_CONTEXT_TRUSTED_ENDPOINT_URL` and `AGENTHUB_MCP_CONTEXT_SECRET`
(fallback `LITERATURE_MCP_CONTEXT_SECRET`). Its signature format differs.
Upgrade the receiver before switching it to the new policy.

## Managed stdio

1. Provision a trusted native host at `C:\Program Files\AgentHub\managed-mcp.exe`
   on Windows or `/opt/agenthub/libexec/managed-mcp` on Linux. Protect the file
   and all parent directories against worker and tenant writes. Verification
   and launch are separate operations. Drain before replacing the binary.
   Run under a restricted OS identity. An empty environment does not isolate
   filesystem, network or OS account permissions.
2. The host must support newline-delimited MCP JSON-RPC and the initialize
   handshake. Select a preinstalled service using `clientInfo.name` equal to
   `agenthub/<name>`. Return that exact service name without the prefix in
   `serverInfo.name`. Never interpret tool data as commands. The host receives
   no extra arguments or inherited environment. Its working directory is the
   host directory. Stderr is discarded. No shell, executable selection,
   user paths, environment overrides or startup arguments are accepted.
3. Reserve a fresh connection UUID. Set `AGENTHUB_MCP_MANAGED_STDIO_PINS`
   directly in the process environment to a JSON array of up to 256 objects.
   Each has exactly `workspace_id`, `connection_id`, `name` and `sha256`.
   Use a unique workspace/name pair, globally unique connection UUID and
   64 lowercase hex digits for the installed file's SHA-256. Names match
   `[a-z][a-z0-9-]{0,62}`. The binary must match on every serving host.
4. Set `AGENTHUB_MCP_MANAGED_STDIO_ENABLED=1` only on provisioned processes.
   Create a connection using `stdio://<name>` and `auth_type` of `NONE`.
   The service assigns the reserved UUID. HTTP credentials, signed context
   and idempotency header forwarding are unavailable. Test and discover
   before importing. Each operation rechecks the pin and opens a fresh
   process. Verify SDK process-group or Windows job cleanup when upgrading
   the pinned MCP dependency. The adapter uses its private lifecycle helpers.
5. To revoke, disable the connection, remove its pin and restart all serving
   processes. Unset the enable flag for a deployment-wide shutdown. Drain
   active sessions before stopping the event loop.

## Limits and recovery

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| AGENTHUB_MCP_CONNECT_TIMEOUT_SECONDS | 5 | HTTP connect and pool wait |
| AGENTHUB_MCP_REQUEST_TIMEOUT_SECONDS | 30 | SDK request and management operation timeout |
| AGENTHUB_MCP_DISCOVERY_MAX_TOOLS | 200 | Tool count and cursor budget |
| AGENTHUB_MCP_DISCOVERY_MAX_SCHEMA_BYTES | 65536 | Discovery schema size |
| AGENTHUB_MCP_DISCOVERY_MAX_PAYLOAD_BYTES | 2097152 | Catalog payload, stdio control traffic and individual outgoing stdio frame |
| AGENTHUB_MCP_TOOL_RESULT_MAX_BYTES | 1048576 | Normalized tool result |

The tool wire budget adds 16 KiB for framing. Stdio counts notifications
while awaiting the matching reply. SDK schema refresh uses the control
budget. API and worker event loops own independent HTTP pools with up to
16 sessions and a 30-second idle TTL. Changes to credentials, headers or
signed claims isolate leases. Tool execution admits four concurrent attempts
per workspace and connection per loop. Three counted failures open the circuit
for 30 seconds, then one probe is admitted. These limits do not enforce
cluster-wide QPS. Discovery and management operations bypass the tool circuit.

Only proven pre-dispatch transient READ failures can retry, at most twice
within the original deadline. Never automatically resubmit an uncertain
WRITE. Treat `UNKNOWN_OUTCOME` as requiring reconciliation and inspect the
run in `NEEDS_ATTENTION`. Verify an authoritative receipt or obtain human
confirmation before deciding what to do next.

For catalog drift, POST `/{connection_id}/diff-tools`. Review changed fields,
then POST `/{connection_id}/sync-tools` with 1–100 distinct `selections`, each
containing the reviewed `tool_id`, `revision_id` and `remote_hash`. Refresh
the diff after a 409. Sync appends revisions without rebinding published
agents. Import new tools separately and review missing tools manually.
