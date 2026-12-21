# API contracts

> **2026-10-05 当前状态**：[功能与证据口径](current-state.md)。T12/T28 已关闭，MCP/Auth UI、反馈、人工接管和专项前端脚本已存在；功能开发已收口，旧计划未完成项为 DEFERRED / FUTURE WORK。历史验收数字按各自日期/SHA 解读。

All versioned routes use `/api/v1`. Every request receives an `X-Request-ID` response
header. Errors use this shape:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed.",
    "request_id": "..."
  }
}
```

M0 system endpoints:

- `GET /api/v1/health`: process liveness only.
- `GET /api/v1/ready`: readiness depends on PostgreSQL only.
- `GET /api/v1/dependencies`: PostgreSQL, Redis, Qdrant and Langfuse status.

## Provider destinations and Wiki draft replacement

Provider credential create/patch normalizes the optional `base_url`. Invalid
or credential-bearing URLs return `PROVIDER_ENDPOINT_INVALID` (422), without
echoing the endpoint. Omitting the patch field preserves it; explicit null
selects the versioned default-intent state. Actual model destinations are
authorized before each connection, independently of API validation. A refused
destination is a non-retryable `MODEL_TARGET_FORBIDDEN` model failure. Newly
published Agent/judge endpoint bindings reject later URL changes before model
dispatch with `AGENT_VERSION_MODEL_BINDING_INVALID`; secret rotation remains
supported. [Outbound contract and operator CIDRs](security/provider-egress.md).

`PUT /api/v1/workspaces/{workspace_id}/agents/{agent_id}/wiki-binding` accepts a
PINNED/LATEST object, JSON null, or an omitted body. Null/omitted body clears only
the draft binding and returns null; published AgentVersions retain their frozen
publication. Invalid object/list shapes still return the standard 422 envelope.

## Run streaming and reconnection

A run's lifecycle is owned by the run, not by the HTTP connection that started it.

- `POST /api/v1/workspaces/{workspace_id}/agent-versions/{agent_version_id}/runs/stream`
  starts a run and streams it as `text/event-stream`.
- `GET /api/v1/workspaces/{workspace_id}/agent-runs/{run_id}/stream?after_sequence=N`
  follows a run this connection did not start. `after_sequence` is the last
  `sequence` of a durable event the client processed. Structural events after it
  are replayed from `agent_run_events` before the connection rejoins the live stream. The
  default `0` replays the run from its first event.

Every frame carries two AgentHub extensions alongside the payload: `sequence` and
`agent_version_id`. **`sequence` is a cursor, not a count** -- `message.delta`
events are deliberately not persisted (doing so would make the log O(tokens) to
buy a typing animation), so gaps in a replayed stream are normal and expected.
Clients advance their replay cursor only for structural events. Each approval
wait records an `approval.required` event with its approval ID. The normal
waiting, completion and cancellation paths commit the event with the Run state.

This event-log replay is transport replay, not deterministic model replay: it returns the
persisted events emitted by the original Run. `message.delta` is intentionally ephemeral,
and resuming an interrupted Run continues its checkpointed graph; starting a new Run or
re-evaluating a case invokes the model again and does not promise identical text.

Dropping the connection no longer aborts the run. A run is aborted only after
`AGENTHUB_RUN_STREAM_GRACE_SECONDS` have passed with no subscriber attached;
reconnecting inside that window cancels the abort. A run executing in the worker
is never aborted for being unwatched, because unwatched is its normal state.

A repeated `client_token` on `POST .../threads/{thread_id}/turns/stream` is not a
new turn and is not an empty stream either: the request is answered with the
stream of the turn that token already opened, replayed from sequence 0. If the
token's turn exists but has not been attached to a run yet -- two requests
racing with the same token -- the second gets `THREAD_TURN_IN_PROGRESS` (409)
and should retry rather than receive a stream that will never carry anything.

The non-streaming `POST .../threads/{thread_id}/turns` uses the same request
identity and race response: an attached duplicate returns the existing turn,
run id and the AgentVersion actually used by that run; a duplicate that arrives
before attachment gets `THREAD_TURN_IN_PROGRESS` (409). The request field is
`input_text` (not `input`). These writes are ordered persistence steps, not one
transaction spanning the turn, run and their events.

Settings:

| Setting | Default | Meaning |
|---|---|---|
| `AGENTHUB_RUN_STREAM_GRACE_SECONDS` | `60.0` | How long an unwatched run keeps going before it is aborted. |
| `AGENTHUB_RUN_EXECUTION_IN_WORKER` | `false` | When on, `POST .../runs/stream` enqueues the run for the Celery worker and the request becomes an ordinary follower of it. Off keeps execution in the API process, which is what Playground single-shot debugging relies on. |

## Approval reconciliation

`GET /api/v1/workspaces/{workspace_id}/approvals/{approval_id}/external-receipt`
requires `reconcile_action` and returns the connector status and a nullable
`verified_conclusion`. A missing,
unavailable or mismatched receipt leaves the action eligible for reconciliation.

`POST /api/v1/workspaces/{workspace_id}/approvals/{approval_id}/reconcile` takes
`conclusion` (`CONFIRMED_SUCCEEDED` or `CONFIRMED_NOT_EXECUTED`) and also requires
`reconcile_action`. By default the
server queries the configured connector and requires a matching verified receipt.
For a human declaration, send `manual: true` with a nonblank `note` explaining
the basis. An optional `receipt` object for the declaration is recorded as a
digest. Repeating the same conclusion for an action is idempotent. The Run's
state depends on its outstanding actions, final output and resume state. Both
endpoints operate on existing actions and their receipts.

## Workspace governance roles

Workspace administrators assign a workspace role to an existing organization
member using the workspace membership API. Each role is scoped to the workspace
where it is assigned. Organization owners and admins retain their organization-wide
access, including approval, reconciliation and release management.

| Workspace role | Access |
|---|---|
| `VIEWER` | Workspace and evaluation reads |
| `DEVELOPER` | Agent, tool, knowledge and evaluation work, including evaluation execution |
| `APPROVER` | Workspace reads and human approve/deny (`approve_action`) |
| `RECONCILER` | Workspace reads, read-only external receipts and reconciliation decisions (`reconcile_action`) |
| `RELEASE_MANAGER` | Workspace and evaluation reads, release policy and gate decision writes (including REGATE), enabling release controls, activation and rollback (`manage_release`) |

Formal gate mutations previously used `evaluation_run`. Assign `RELEASE_MANAGER`
in the relevant workspace when an existing developer needs to own formal release
decisions. The role assignment replaces the existing workspace role. Draft
publication still uses the existing Agent editing permission.

Migration `0082_workspace_governance` binds each workspace membership to an
organization membership. It removes historical workspace membership rows whose
users have already left the organization. Future organization removals delete
associated workspace roles in the same transaction. Rejoining the organization
requires a new workspace assignment.

## What a run response shows, and to whom

Reading a run requires `workspace_read`, which every VIEWER holds. That buys the
run's identity, status, counters, token usage and cost -- the same safe surface
the M6 observability projection exposes. It does not buy `input_text` or
`final_output`: those are the user's prompt verbatim and the model's answer
verbatim, and a role that may not run an agent may not read what was sent to one.

For a caller holding only `workspace_read`, both fields are returned as `null`.
A caller holding `agent_run` gets them populated. The fields are always present
in the response shape -- their presence is frozen contract, their content is
gated -- so clients must treat `null` as "withheld or absent", not as "empty
string". No permission was added for this; `agent_run` already existed.

## Per-run cost ceiling

`runtime_config.max_cost_micro_usd` (optional, integer micro-USD, `1` ..
`100_000_000`) caps what one run may spend. It is frozen into the published
`AgentVersion` like every other runtime limit; omitting it leaves the run
uncapped, which is what every agent published before the field existed has.

The ceiling is checked *before* each model call, not after -- a ceiling that only
notices it has been passed is a report, not a limit. On breach the run reaches the
existing `NEEDS_ATTENTION` terminal state (not `FAILED`: nothing malfunctioned, a
human has to decide whether to raise the budget or abandon the work) with one of:

- `AGENT_COST_LIMIT_EXCEEDED` -- measured spend reached the ceiling.
- `AGENT_COST_UNMEASURABLE` -- spend so far is unpriced or not in USD, so the
  ceiling cannot be enforced. The run stops rather than pretending to be capped.

## Long-term memory: what a human may do to it

Memory management requires a user identity and either `agent_run` or `agent_edit`
in the requested workspace. Every operation checks the agent in that workspace.

- `GET /api/v1/workspaces/{workspace_id}/agents/{agent_id}/memories` accepts
  `scope=private` (the caller's entries, default), `scope=shared` (team entries),
  or `scope=all` (the union). Both the page and `total` exclude other users'
  private entries. Combine `status` (ACTIVE, SUPERSEDED, INVALIDATED), `kind`
  (FACT, PREFERENCE, DECISION, CONSTRAINT), `q` (literal substring, up to 200
  characters), `limit` (1–100) and `offset` (zero or greater).
- `POST .../memories` creates a private entry. Supply `content` (8–400
  characters after whitespace normalization) and optionally `kind`,
  `expires_at` (future), `condition`, `scope_tags` and `supersedes_memory_id`.
  A duplicate active statement with different scope returns
  `409 MEMORY_SCOPE_CONFLICT`.
- `POST .../memories/{memory_id}/invalidate` is idempotent for private entries.
- `POST .../memories/{memory_id}/reactivate` returns `409 MEMORY_NOT_INVALIDATED`
  when the entry is already active.

There is no delete route. Shared entries are read-only, including for editors.
Attempts to invalidate or reactivate shared or another user's entries return
404. Shared results have null `owner_user_id`, `thread_id` and `source_run_id`,
and an empty `provenance` object. Responses omit `content_hash`.

Creating a new draft without `runtime_config.memory` enables user-scoped
long-term memory. An explicit empty block disables both long-term memory and
thread history search. Historical published versions keep their frozen settings.
To change selection, include the desired settings under `runtime_config.memory`
on create or PATCH and publish a new version. An example memory block follows.

```json
{
  "long_term_memory": true,
  "scope": "USER",
  "active_scope_tags": ["work"],
  "selection_policy": "hybrid_v1"
}
```

Expiration and scope checks precede embedding. One matching normalized tag
suffices. Without tags, a condition must itself match an active tag. Query
text cannot activate tags. For user-scoped recall, a relevant team
`CONSTRAINT` takes priority over a conflicting private `PREFERENCE` without
changing either stored entry. The conflict check uses shared query terms or
high semantic similarity.

Semantic scoring is off by default. `AGENTHUB_MEMORY_SEMANTIC_ENABLED` and
`AGENTHUB_THREAD_HISTORY_SEMANTIC_ENABLED` opt in independently and require
the local BGE-M3 adapter. External knowledge embedding clients cannot receive
private memory or history through these paths. `hybrid_v1` accepts lexical or
semantic matches and falls back to lexical filtering without scores.
`lexical_overlap_v1` requires a lexical match. Omitting the policy preserves
the selector's ordering without an additional filter. History search also
requires the agent's `thread_history_search` switch.

Selection is frozen in `agent_runs.effective_memory_snapshot`. New snapshots
include `selected_at`, `memory_ids` and `memory_content_hashes`. Replay fails
closed on a missing or changed hashed row. Older ID-only snapshots remain
readable. Invalidating a memory preserves previous selections. Only memories
that survive final context admission update `last_used_at`. New memory-enabled
versions receive an independent `max_memory_tokens` budget. Legacy snapshots
without a limit keep their historical shared pool.

## MCP connection management

These workspace-scoped routes manage remote MCP servers. Importing a remote tool
creates a normal governed AgentHub Tool; discovery alone does not persist or import it.

| Method | Route | Purpose |
|---|---|---|
| `GET` / `POST` | `/api/v1/workspaces/{workspace_id}/mcp-connections` | List connections / create a connection (`201`). |
| `GET` / `PATCH` | `/api/v1/workspaces/{workspace_id}/mcp-connections/{connection_id}` | Read / update a connection. |
| `POST` | `/api/v1/workspaces/{workspace_id}/mcp-connections/{connection_id}/rotate-secret` | Replace its secret. |
| `POST` | `/api/v1/workspaces/{workspace_id}/mcp-connections/{connection_id}/test` | Test reachability and MCP handshake. Remote failure is returned as `200` with `unavailable` and a normalized failure code; request/authorization errors remain 4xx. |
| `POST` | `/api/v1/workspaces/{workspace_id}/mcp-connections/{connection_id}/discover-tools` | Read the remote catalog without importing or persisting it. |
| `POST` | `/api/v1/workspaces/{workspace_id}/mcp-connections/{connection_id}/import-tool` | Promote one selected remote tool into a governed Tool at revision 1 (`201`). Governance fields are supplied by the importer, not trusted from remote annotations. |

## Evaluation ablation and release gates

The following routes share the `/api/v1/workspaces/{workspace_id}/evaluation` prefix:

| Method | Suffix | Purpose |
|---|---|---|
| `POST` | `/experiment-runs/{run_id}/comparisons/{comparison_id}/ablation` | Create and persist the ablation for a comparison. |
| `GET` | `/experiment-runs/{run_id}/comparisons/{comparison_id}/ablation` | Retrieve the persisted ablation. |
| `POST` / `GET` | `/release-gate-policies` | Create an immutable policy (`201`) / list workspace policies. |
| `GET` | `/release-gate-policies/{policy_id}` | Retrieve a policy. |
| `POST` | `/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates` | Evaluate a comparison against the supplied `policy_id` and persist the decision (`201`). |
| `GET` | `/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates` | List persisted decisions for a comparison. |
| `GET` | `/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates/{policy_id}` | Retrieve a decision by policy. |

### HOLDOUT answer custody

Workspace administrators use `PUT` or `DELETE` on
`/datasets/{dataset_id}/holdout-answer-access/{user_id}` to grant or revoke answer
access for an existing workspace member. Both operations return `204` and are
idempotent. The grant covers the specified dataset and expires when the user's
workspace membership is removed. Migration `0083_holdout_answer_grants` starts
with an empty grant table.

`GET /datasets/{dataset_id}/versions/{version_id}?include_expected=true`
returns HOLDOUT answers only with a dataset grant. The normal response retains
DEV answers and redacts HOLDOUT answers to `{}`. Explicit answer reads are sent
with `Cache-Control: no-store`. A successful answer read records the actor,
dataset, version and number of answers in the audit log. The log stores no answer
content. Formal Run exposure records continue to track execution separately.

### Formal HOLDOUT exposure

`HOLDOUT_VALIDATION` and `RELEASE_GATE` require a positive integer
`budget_policy.holdout_max_exposures` when creating an experiment. They share a
single ceiling for each workspace and published DatasetVersion. The first
accepted Run fixes the shared ceiling within any previously frozen ceiling.
Earlier exposure records count toward it.
Changing an experiment's purpose or creating a separate experiment over that
version draws from the same quota.

`GET /experiments/{experiment_id}` returns `shared_holdout_budget` for a frozen
HOLDOUT budget. Its `max_exposures`, `used_exposures` and `remaining_exposures`
describe the dataset version shared by both formal uses. An experiment that
requests a smaller limit still spends from the frozen shared budget. The field
is `null` for DEV and for versions whose shared limit has yet to be frozen.

Every accepted Run creation records one exposure in the same database transaction
as the reservation and the Run. Repeated successful POST requests create separate
Runs and exposures. Cancellation keeps the exposure, including when the Run was
still queued. DEV runs create zero HOLDOUT exposures. Historical Runs and their
exposure records remain readable. Starting another Run from a legacy experiment
with a missing ceiling requires creating an experiment with an explicit budget.

### Agent release activation

`POST /api/v1/workspaces/{workspace_id}/agents/{agent_id}/release/activate`
requires `decision_id` for the latest gate decision for the configured policy
and the supplied run and comparison. The decision must be a current-method PASS.
The selected PASS must bind the latest run-wide assessment from the current
verifier. Activation checks the assessment and facts hashes, verified trial
coverage, the evidence level and configured evidence dimensions. Historical gate
decisions and assessments remain readable.

### Scoring revisions and REGATE

Scoring revisions bind a published profile and its hash, exact scorer versions
and implementations, and the evidence facts hash. Profile hashes include the
configured evidence requirements. Existing published profile and scoring hashes
remain readable under their recorded contract.

The current gate method is `release_gate_v3`. When supplied a scoring revision,
REGATE derives safety failures, score coverage and paired statistics from its
persisted trial snapshot. Required metrics with missing or inconsistent coverage
can make a decision inconclusive. Historical aggregate-only snapshots remain
readable. Construct a new scoring revision to obtain trial-level statistics.

REGATE can append a new V3 decision under the same comparison and release
policy when scoring or evidence changes. The decision records the predecessor,
scoring revision, and evidence assessment used. Retrying the same revision
request returns its original decision ID. To append another revision, select
the current decision as the predecessor. A new scoring revision with no
assessment supports diagnostics. To use that revision for activation, select the
assessment for the same evidence facts. The comparison's decision list retains
its history, and the policy-specific read returns the current decision for
activation.

Migration `0084_eval_gate_partial_identity` preserves existing decisions.
Downgrade to `0083` is refused when the old uniqueness constraint would reject
stored V3 history.

## Retrieval model warm-up

`AGENTHUB_KNOWLEDGE_WARM_MODELS_ON_START` (default `false`) loads the embedder,
the sparse encoder and the reranker at process start instead of inside the first
`search_knowledge` call.

It is a correctness setting, not a tuning knob. A cold process needs ~35s to load
both models; a tool call is given 30. Without warm-up the first retrieval after
every deploy fails with `TOOL_TIMEOUT`, which reaches the user as "the knowledge
base does not have that" rather than "the system is not ready yet".

Default off because turning it on downloads ~3.3GB of weights the first time.
Any deployment that serves `search_knowledge` should turn it on; the shipped
compose file does, for both `api` and `worker`.

## LLM-as-judge (evaluation)

`POST /api/v1/workspaces/{workspace_id}/evaluation/experiments` accepts an optional
`judge_model_profile_id`. When present, the profile is resolved through the same
path agent publication uses and its non-secret projection is frozen into the
experiment's `evaluator_manifest`, reduced to an `evaluator_version` of the form
`jv1-<16 hex>`. Changing the judge model therefore changes the evaluator version,
and the existing `evaluator_version_mismatch` / `NOT_COMPARABLE` guard refuses to
compare experiments scored by different judges. No new permission is involved:
choosing a judge is part of `evaluation_manage`.

## Frozen snapshot chunk preview (T12)

`GET /api/v1/workspaces/{workspace_id}/knowledge-bases/{knowledge_base_id}/snapshots/{snapshot_id}/chunks`

- Requires knowledge-content access (`knowledge_run`); workspace/KB/snapshot scope and frozen membership integrity are validated by the existing snapshot service.
- `limit`: default 10, range 1–20; `offset`: nonnegative. Returns snapshot identity/hash, pagination total and chunk revision/ordinal/content.
- Each text is capped at 4096 characters with an explicit `truncated` flag. Preview uses the frozen snapshot members, including retained historical revisions; it does not re-resolve LATEST.
- The web binding and KB snapshot rows share the preview component; unknown permission and stale page/session identities do not display prior content.

## Feedback and human handoff

All paths below have the prefix `/api/v1/workspaces/{workspace_id}`; the runtime OpenAPI is the field-level reference.

| Path | Behavior |
| --- | --- |
| POST/GET `/runs/{run_id}/feedback` | Submit/read retained ratings, problem labels and proposed correction under content permission |
| POST `/feedback/{feedback_id}/review` | Explicit authorized review with version/concurrency checks |
| POST `/feedback/{feedback_id}/import-dev` | Atomically import reviewed correction into a new DEV dataset draft; does not mutate a published dataset or auto-accept holdout |
| GET/POST `/artifacts/{artifact_id}/handoff` | Read/open a retained case tied to immutable source artifact |
| GET `/threads/{thread_id}/handoffs`, GET `/handoffs/assignees` | Workspace-scoped projections and eligible operator list |
| POST `/handoffs/{case_id}/assign`, `/claim`, `/close` | Assignment/claim/closure enforce actor role, membership and expected version |

Handoff states are OPEN/ASSIGNED/IN_PROGRESS/CLOSED, independent of Run and Approval states.
Closing cannot authorize or repeat a tool, clear UNKNOWN_OUTCOME, or delete source evidence. Historical handoff artifacts/threads are retained.
Detailed contracts: [feedback](reviews/AgentHub-面试增强M-I2契约与设计-20261002.md), [handoff](reviews/AgentHub-人工接管首版契约-20261003.md).

## Support ticket requests in conversation history

`GET /api/v1/workspaces/{workspace_id}/threads/{thread_id}/turns` includes `ticket_requests` on support turns. Each receipt includes the approval ID, decision status and execution status of a recorded `create_ticket` request for that Run. An empty array means no such request was recorded. `null` means the projection does not apply. A reader with `support_records_read` also receives `ticket_id` and `ticket_ref` when the approved, successful action's stored result and idempotency key identify a local business ticket. Viewer responses omit these fields. The approval detail, workspace approval list and run approval list redact arguments and results for Viewers.

## Customer and ticket records

All paths in the table start at `/api/v1/workspaces/{workspace_id}/support`. Organization owners and admins with workspace access, and workspace developers, can operate the records. Viewers retain read access to the approval states. Controlled evaluation fixtures are excluded from the operator API.

| Method and path | Behavior |
| --- | --- |
| GET `/customers` | Search by reference, name or email using literal case-insensitive substring `q`. Returns `{items, total}`. |
| POST `/customers` | Supply `customer_ref`, `name` and optional `email`. The first matching reference creates a record (201). A retry with the same normalized details returns the same ID (200). Conflicting details return 409. |
| GET `/customers/{id}/tickets` | Lists all statuses for that customer, including closed tickets. Returns `{items, total}`. |
| GET `/tickets/{id}` | Reads the ticket, its current version and the customer's reference and name. |
| PATCH `/tickets/{id}` | Supply `expected_version` and `status`. An active ticket can move to `PENDING`, `IN_PROGRESS` or `CLOSED`. A status change increments the version. A conflicting stale write returns 409. Repeating an immediately confirmed update returns the current record without a second audit event. Closure is terminal. |

Both lists accept `limit` (1–200, default 50) and `offset` (default 0). Tickets start at version 1 and are created by the governed action. A successful approval response records the historical action outcome. Read the ticket detail for its current status. The model's open-ticket lookup excludes closed tickets.

Application workbenches can request `GET /api/v1/workspaces/{workspace_id}/agents?published_only=true` to select agents that have at least one published version. The default list includes drafts.

`GET /api/v1/workspaces/{workspace_id}/threads?include_turn_count=true` includes the number of persisted turns in each thread on the requested page. This lets the support and research conversation lists display counts in the same request without fetching prompts, answers or artifacts for every conversation.

## Interactive evaluation budgets

Case evidence includes a nullable `budget` projection with exact decimal strings for the CNY limit, reserved amount, provider-bill settlement and available balance. The read permission remains `evaluation_read`. Worker configuration and the operator bill-import command are described in the [case budget deployment guide](deployment/case-budgets.md).

## Memory quality is narrower than storage guarantees

Memory reads require `agent_run` or `agent_edit`; overrides require `agent_edit`. Workspace metadata permission alone does not grant memory content access.
Automatic writes to an agent's shared pool require the run actor's current
`agent_edit` permission. Start a standalone line with `Team memory:` or
`团队记忆：` followed by one team fact or rule. Shared extraction sends only
eligible marked lines to the model. Storage requires an exact match to an eligible
source statement, keeps that statement without a duplicate evidence quote,
and rejects recognized personal, sensitive and instruction-like content.
Recovery revalidates the source and permission before recording. The gate
applies to new extraction work and resumed jobs. Previously recorded entries
retain their visibility.

Exact evidence, bounded candidates, scope and de-duplication are code gates; durable/shared/private/hostile semantic acceptance is not a deterministic code guarantee.
The small [quality probes](reviews/AgentHub-closure-memory-quality-20261005.md) retained inappropriate grounded writes and irrelevant admissions.
Two contradictory ACTIVE facts can coexist; SUPERSEDED is reserved, not automatically generated. No TTL/decay/capacity cleanup contract is implemented.
New injected Memory remains UNTRUSTED and cannot rewrite published ToolPolicy or caller identity; the new probe did not exercise an actual refund.

## Grounded citation QA

`POST /api/v1/knowledge/query` takes a workspace, knowledge base, concrete snapshot, model profile and question. The default `output_mode` is `JSON_SCHEMA` and requires the entire resolved model chain to support native structured output. Clients can explicitly request `PROMPT_JSON` for text models. In that mode the same schema enters the budgeted system prompt and the service validates the returned JSON, citation IDs and answer markers before returning it. A provider error does not switch modes.

HTTP 502 retains `MODEL_BAD_RESPONSE` for unusable gateway responses and `CITATION_QA_INVALID_MODEL_OUTPUT` for invalid model answers. The `knowledge.qa.output_failure` trace records the validation attempt and a fixed failure category. Its `output_limit_reached` field reports whether the provider returned a length stop when that information is available. A failure on attempt 1 may precede a successful citation correction within the same HTTP request.

The response contains `answer`, `citations`, `insufficient_evidence` and the retrieval trace. An empty evidence set returns `insufficient_evidence=true` without generation. An accepted insufficient answer has no citations. A supported answer must cite one or more IDs actually visible to that request. The default evidence rendering includes available document-level supersession and effective-date fields. These are the stored document lifecycle values at query time. The pinned snapshot selects document revisions. Model declarations, returned IDs and syntactic validation do not establish that every individual factual claim is correct.
